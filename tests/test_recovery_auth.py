from contextlib import ExitStack, redirect_stderr, redirect_stdout
import importlib.util
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from recovery import Chain
from run import PROJECT, execute
from siwc import RESOURCE, Sessions, Vault
from siwc_backend import RecoveryAuthorizationMismatch, request_approval
from test_siwc import NOW, PAPER, Provider, Terminal


class RecoveryAuthorizationTests(unittest.TestCase):
    def test_concurrent_continue_stops_before_authentication_or_worker(self):
        with TemporaryDirectory() as temp:
            runtime=Path(temp)
            work=runtime/'work'
            root=work/'root'
            root.mkdir(parents=True)
            source=runtime/'fixture.pdf'
            source.write_bytes(b'fixture')
            chain=Chain(work,'root')
            with chain.locked(create=True):
                config={'cache_identity':{},'source_path':str(source),'resource_mode':'default','repairs':[],
                        'bound_regions':[],'online':True}
                index=chain.begin(root,config)
                chain.finish(index,root)
            args=SimpleNamespace(worker=False,low_memory=False,run_id='child',source=source,live=True,
                                 probe_pages=None,profile=None,collect_plan=False,reviewed_continuation=None,
                                 continue_from='root',offline_only=False,siwc_model=None,protect_regions=None,repairs=None)
            with (chain.locked(),patch('run.HERE',runtime),patch('siwc.Sessions') as auth,
                  patch('run.supervise') as dispatch,ExitStack() as stack):
                with self.assertRaisesRegex(ValueError,'already active'):
                    execute(args,None,stack)
                auth.assert_not_called()
                dispatch.assert_not_called()
                self.assertFalse((work/'child').exists())

    def test_same_registration_new_grant_and_other_registration_both_stop_before_catalog(self):
        with TemporaryDirectory() as temp:
            provider=Provider()
            sessions=Sessions(Vault(Path(temp)),provider,provider.browser,lambda: NOW)
            profile=sessions.login()
            preview={'registration':profile,'binding':sessions.binding(profile),'plan_id':'b'*64,
                     'reviewed':24,'draft_pending':0,'missing':4}
            for different in (False,True):
                if different:
                    provider.client='oaiapp_another_registration'
                sessions.login(None if different else profile)
                with self.assertRaises(RecoveryAuthorizationMismatch) as failure:
                    request_approval(sessions,'fixture-model',PAPER,'child','fixture',
                                     recovery=preview,stdin=Terminal('SEND aaaaaaaaaaaa child bbbbbbbbbbbb\n'))
                expected='active registration differs' if different else 'authorization session for this registration changed'
                self.assertIn(expected,str(failure.exception))
                self.assertIn('24 reviewed',str(failure.exception))
                self.assertIn('sent no document data',str(failure.exception))
            self.assertNotIn(RESOURCE+'/models',provider.calls)
            self.assertNotIn(RESOURCE+'/responses',provider.calls)

    def test_entry_preflight_does_not_invent_worker_or_missing_plan(self):
        spec=importlib.util.spec_from_file_location('auth_recovery_entry',PROJECT/'skills/paperbridge-lite/scripts/entry.py')
        entry=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry)
        with TemporaryDirectory() as temp:
            source=Path(temp)/'fixture.pdf'
            source.write_bytes(b'fixture')
            output=io.StringIO()
            args=['entry','translate',str(source),'--run-id','never-created','--model','fixture-model']
            with (patch('sys.argv',args),patch.object(entry,'PYTHON',Path(entry.sys.executable)),
                  patch.object(entry,'WORK',Path(temp)),patch.object(entry,'translation_preflight'),
                  patch.object(entry.subprocess,'run') as run,
                  redirect_stdout(io.StringIO()),redirect_stderr(output)):
                run.return_value.returncode=1
                self.assertEqual(entry.main(),1)
                run.assert_called_once()
            self.assertIn('before creating a task',output.getvalue())
            for wrong in ('stage=worker','no eligible sealed plan','Task evidence:'):
                self.assertNotIn(wrong,output.getvalue())
            self.assertFalse((Path(temp)/'never-created').exists())
