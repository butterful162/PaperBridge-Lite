from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from adapter import AdapterError
from run import PROJECT
from service import LitePolicy
from siwc import RESOURCE, TOKEN, SIWCError, Sessions, Vault, provider_error
from siwc_backend import SubscriptionBackend, request_approval
from test_siwc import ACCESS, NOW, PAPER, REFRESH, Provider, Terminal


class AuthUXTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.vault = Vault(Path(temp.name))
        self.provider = Provider()
        self.now = NOW
        self.sessions = Sessions(self.vault,self.provider,self.provider.browser,lambda: self.now)
        self.output = io.StringIO()
        transcript = redirect_stdout(self.output)
        transcript.__enter__()
        self.addCleanup(transcript.__exit__,None,None,None)
        self.addCleanup(self.no_model_requests)

    def no_model_requests(self):
        self.assertNotIn(RESOURCE+'/responses',self.provider.calls)

    def approve(self, text, model=''):
        return request_approval(self.sessions,model,PAPER,'task','fixture',stdin=Terminal(text),setup=True)

    def test_first_sign_in_model_choice_and_remembered_model(self):
        with self.assertRaisesRegex(SIWCError,'authorization_denied'):
            self.approve('\n')
        self.assertEqual(self.provider.calls,[])
        approval = self.approve('ADD\nfixture-model\nSEND aaaaaaaaaaaa\n')
        self.assertEqual(approval.model,'fixture-model')
        self.assertEqual(self.sessions.accounts()[0]['session_status'],'local_session_available')
        self.assertEqual(self.approve('SEND aaaaaaaaaaaa\n').model,approval.model)
        self.assertEqual(len(self.provider.forms),1)
        self.assertIn('Saved model: fixture-model',self.output.getvalue())
        for value in (ACCESS,REFRESH,'fixture-code','id_token_hint'):
            self.assertNotIn(value,self.output.getvalue())

    def test_missing_registration_and_callback_denial_are_distinct(self):
        with self.assertRaisesRegex(SIWCError,'unknown_registration'):
            self.sessions.login('a'*24)
        self.assertFalse(self.vault.file.exists())
        for error in ('access_denied','unknown_registration'):
            self.sessions.browser=lambda build: self.provider.browser(build,error=error)
            with self.assertRaisesRegex(SIWCError,'authorization_denied' if error=='access_denied' else error):
                self.approve('ADD\nfixture-model\nSEND aaaaaaaaaaaa\n')
        self.assertEqual(self.provider.calls,[])
        self.assertEqual(self.sessions.accounts(),[])

    def test_identity_without_plan_or_refresh_is_retained_without_access(self):
        self.provider.scopes = 'openid profile email'
        request = self.provider.json

        def no_refresh(url, **kwargs):
            reply = request(url,**kwargs)
            if url==TOKEN:
                reply.pop('refresh_token')
            return reply

        with patch.object(self.provider,'json',side_effect=no_refresh):
            with self.assertRaisesRegex(SIWCError,'plan_permission_required'):
                self.approve('ADD\nfixture-model\nSEND aaaaaaaaaaaa\n')
        profile, = self.sessions.accounts()
        self.assertEqual(profile['session_status'],'plan_permission_required')
        self.assertFalse(profile['locally_signed_in'])
        self.assertNotIn(RESOURCE+'/models',self.provider.calls)
        self.assertIsNone(self.sessions.logout(profile['profile']))

    def test_local_registration_check_and_no_email_based_selection(self):
        first = self.sessions.login()
        self.provider.client='oaiapp_second_registration'
        second=self.sessions.login()
        self.provider.client='oaiapp_third_registration'
        self.provider.identity['sub']='different-subject'
        third=self.sessions.login()
        self.assertEqual({r['email'] for r in self.sessions.accounts()},{'reader@example.invalid'})
        for profile in (first,second,third):
            self.sessions.select(profile)
            self.assertEqual(self.sessions.selected()[0],profile)
        with self.vault.locked() as data:
            data['profiles'][third]['issuer']='https://fixture.invalid'
            self.vault.save(data)
        with self.assertRaisesRegex(SIWCError,'registration_identity_mismatch'):
            self.sessions.select(third)
        self.assertEqual(self.sessions.accounts()[-1]['session_status'],'registration_identity_mismatch')

    def test_model_unavailable_and_send_cancellation(self):
        active=self.sessions.login()
        binding=self.sessions.binding(active)
        self.sessions.model_preference(active,binding,'hidden')
        with self.assertRaisesRegex(SIWCError,'model_not_available_for_account'):
            self.approve('fixture-model\nSEND aaaaaaaaaaaa\n')
        with self.assertRaisesRegex(SIWCError,'document_submission_not_authorized'):
            self.approve('\n',model='fixture-model')
        self.assertEqual(self.sessions.model_preference(active,binding),'hidden')

    def test_refresh_failure_keeps_transient_session_and_clears_terminal(self):
        active=self.sessions.login()
        self.now += 3550
        self.assertEqual(self.sessions.accounts()[0]['session_status'],'refresh_due')
        self.provider.failures[TOKEN]=SIWCError('network_or_protocol_error',category='network')
        snapshot=self.vault.file.read_bytes()
        with self.assertRaisesRegex(SIWCError,'Connection could not be verified'):
            self.approve('SEND aaaaaaaaaaaa\n',model='fixture-model')
        self.assertEqual(self.vault.file.read_bytes(),snapshot)
        self.provider.failures[TOKEN]=SIWCError('invalid_grant',400)
        with self.assertRaisesRegex(SIWCError,'invalid_grant'):
            self.sessions.models(active)
        self.assertEqual(self.sessions.accounts()[0]['session_status'],'revoked_or_invalid')

    def test_concurrent_refresh_preserves_binding_and_rotates_once(self):
        active=self.sessions.login()
        original=self.sessions.binding(active)
        self.now += 3550
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures=[executor.submit(self.sessions.models,active,binding=original) for _ in range(2)]
            self.assertTrue(all(f.result(timeout=8)=={'fixture-model':'Fixture'} for f in futures))
        self.assertEqual(self.sessions.binding(active),original)
        self.assertEqual([f['grant_type'] for f in self.provider.forms],['authorization_code','refresh_token'])

    def test_concurrent_login_cannot_activate_a_stale_choice(self):
        both=threading.Barrier(2)
        other=Provider()
        other.client='oaiapp_parallel_registration'

        def gated(provider, callback):
            result=provider.browser(callback)
            both.wait(timeout=5)
            return result

        first=Sessions(self.vault,self.provider,lambda cb: gated(self.provider,cb),lambda: NOW)
        second=Sessions(self.vault,other,lambda cb: gated(other,cb),lambda: NOW)
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures=[executor.submit(s.login) for s in (first,second)]
            results=[]
            for future in futures:
                try:
                    results.append(future.result(timeout=9))
                except SIWCError as error:
                    self.assertEqual(error.code,'registration_changed_during_login')
        self.assertEqual(len(results),1)
        self.assertEqual(self.sessions.selected()[0],results[0])
        self.assertNotIn(RESOURCE+'/responses',other.calls)

    def test_relogin_between_approval_check_and_transport_stops_request(self):
        active=self.sessions.login()
        approval=self.approve('SEND aaaaaaaaaaaa\n',model='fixture-model')
        policy=LitePolicy(PROJECT/'translation-instructions.txt',PROJECT/'cv-glossary.json')
        backend=SubscriptionBackend(self.sessions,approval,policy)
        with patch.object(policy,'assert_current',side_effect=lambda: self.sessions.login(active)):
            with self.assertRaisesRegex(AdapterError,'approval_does_not_match_request'):
                backend.translate('{}',1)
        self.assertNotEqual(self.sessions.binding(active),approval.binding)
        self.assertEqual(backend.requests,0)

    def test_provider_secret_is_never_in_error(self):
        secret='privatecredentials'
        failure=provider_error({'error':{'code':secret,'message':'raw '+secret}},400,secrets=(secret,))
        self.assertNotIn(secret,str(failure))
        self.assertNotIn(secret,str(failure.diagnostic))
