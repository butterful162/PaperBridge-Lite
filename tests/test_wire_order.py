from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from diagnostics import atomic_json, read_json
from recovery import Chain, WIRE_ORDER_SCHEMA, ZERO, WireOrderError, make_plan, save_root_plan
from run import PROJECT, execute, live_candidates, sha
from service import LitePolicy


class WireOrderGateTests(unittest.TestCase):
    def setUp(self):
        sandbox = TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.runtime = Path(sandbox.name)
        self.work = self.runtime/'work'
        self.work.mkdir()
        self.source = self.work/'fixture.pdf'
        self.source.write_bytes(b'test identity')
        self.sources = ['The sample is stable {v1}.','The chamber is dry.']
        self.scope = {'regions':{}}
        self.layout = {'source_sha256':sha(self.source),'title':None,'wire_units':2,
                       'natural_language_units':2,'protected_wire_units':0,'scope_status':'SCOPE_SAFE',
                       'selected_pages':'1','joined':[],'local_lines':[]}
        self.policy = LitePolicy(PROJECT/'translation-instructions.txt',PROJECT/'cv-glossary.json')
        self.profile = {'model':'fixture','source_sha256':sha(self.source),'backend':'fixture',
                        'registration':'c'*24,'grant':'d'*64}
        self.plan = self.make_plan([])
        self.config = {'cache_identity':self.profile,'source_path':str(self.source),'resource_mode':'default',
                       'repairs':[],'bound_regions':[],'online':True,'wire_order_schema':WIRE_ORDER_SCHEMA}

    def make_plan(self, context):
        return make_plan(self.sources,self.sources,[self.sources],context,self.scope,self.layout,self.policy,self.profile)

    def prepare(self, name, *, save=True, plan=None):
        folder = self.work/name
        folder.mkdir()
        chain = Chain(self.work,name)
        with chain.locked(create=True):
            index = chain.begin(folder,self.config)
            identity = index['nodes'][0]['identity']
            if save:
                save_root_plan(folder,identity,plan or self.plan,self.sources,Counter(self.sources),self.policy)
            chain.finish(index,folder)
        return folder,chain,index

    def test_sealed_witness_missing_corrupt_hash_and_cross_root_block_before_transport(self):
        folder,chain,index = self.prepare('root')
        other,_,_ = self.prepare('other')
        path = folder/'wire-order.json'
        valid = read_json(path)
        args = SimpleNamespace(worker=False,low_memory=False,run_id='child',source=self.source,live=True,
                               probe_pages=None,profile=None,collect_plan=False,reviewed_continuation=None,
                               continue_from='root',offline_only=False,siwc_model=None,protect_regions=None,repairs=None)
        with (patch('siwc_backend.SubscriptionBackend') as Model,patch('run.HERE',self.runtime),
              patch('siwc.Sessions') as Sessions):
            for variant in ('missing','invalid_json','hash_changed','other_task'):
                with self.subTest(variant=variant):
                    if variant == 'missing':
                        path.unlink()
                    elif variant == 'invalid_json':
                        path.write_bytes(b'{')
                    elif variant == 'hash_changed':
                        atomic_json(path,{**valid,'occurrences':[1,2]})
                    else:
                        path.write_bytes((other/path.name).read_bytes())
                    with ExitStack() as stack,self.assertRaisesRegex(ValueError,'evidence changed'):
                        execute(args,None,stack)
                    Sessions.assert_not_called()
                    self.assertFalse((self.work/'child').exists())
                    self.assertEqual(Model.return_value.translate.call_count,0)
            # Even if a replacement was independently sealed, its root binding is required.
            chain.finish(index,folder)
            with self.assertRaisesRegex(WireOrderError,'does not bind'):
                chain.wire_order(chain.verify(),self.plan,online=True)
            self.assertEqual(Model.return_value.translate.call_count,0)

    def collect(self, folder, config, returned, grant):
        def upstream(service, *args):
            service.observed = dict.fromkeys(returned)
            service.occurrences = Counter(returned)
            return ()

        with (patch('run.HERE',self.work),patch('run.scope_safety',return_value='SCOPE_SAFE'),
              patch('run.with_service',side_effect=upstream)):
            return live_candidates(self.source,folder,self.source,'1','',None,None,[],[],
                                   subscription=(object(),grant),scope=self.scope,recovery=config)

    def test_collection_and_send_drift_never_request_mock_model(self):
        folder,chain,index = self.prepare('root')
        context_plan = self.make_plan([{'role':'user','content':'Alternate context'}])
        _,second,index2 = self.prepare('context',plan=context_plan)
        legacy = {**index['nodes'][0]['identity']['config']}
        legacy.pop('wire_order_schema')
        with patch('siwc_backend.SubscriptionBackend') as Model:
            for name,returned,plan,witness,grant,reason in (
                ('add',[*self.sources,'An additional observation.'],self.plan,chain.wire_order(index,self.plan,online=True),self.plan['plan_id'],'membership'),
                ('missing',self.sources[:1],self.plan,chain.wire_order(index,self.plan,online=True),self.plan['plan_id'],'membership'),
                ('duplicate',[*self.sources,self.sources[0]],self.plan,chain.wire_order(index,self.plan,online=True),self.plan['plan_id'],'occurrence'),
                ('placeholder',[self.sources[0].replace('{v1}','{v2}'),self.sources[1]],self.plan,chain.wire_order(index,self.plan,online=True),self.plan['plan_id'],'membership'),
                ('context',self.sources,context_plan,second.wire_order(index2,context_plan,online=True),context_plan['plan_id'],'scope drifted'),
                ('legacy',self.sources[::-1],self.plan,None,self.plan['plan_id'],'without a trusted'),
                ('consent',self.sources[::-1],self.plan,chain.wire_order(index,self.plan,online=True),'0'*64,'Document approval'),
            ):
                with self.subTest(name=name):
                    target = self.work/name
                    if name == 'context':
                        target = self.work/'context-worker'
                    target.mkdir()
                    recovery = {**legacy,'expected_plan':plan['plan_id'],'wire_plan':plan,'wire_witness':witness,
                                'checkpoints':[],'prior_usage':ZERO}
                    with self.assertRaisesRegex(WireOrderError,reason):
                        self.collect(target,recovery,returned,SimpleNamespace(plan_id=grant))
                    self.assertEqual(Model.return_value.translate.call_count,0)

    def test_root_crash_between_atomic_files_or_failed_readback_never_sends(self):
        for name in ('crash','bad_readback'):
            with self.subTest(name=name),patch('siwc_backend.SubscriptionBackend') as Model:
                folder,_,index = self.prepare(name,save=False)
                identity = index['nodes'][0]['identity']

                def write(path, record):
                    if path.name == 'approved-plan.json' and name == 'crash':
                        raise SystemExit(93)
                    atomic_json(path,record)
                    if path.name == 'approved-plan.json' and name == 'bad_readback':
                        atomic_json(path,{**record,'plan_id':'0'*64})

                cfg = {**self.config,'task_identity':identity,'checkpoints':[],'prior_usage':ZERO}
                error = SystemExit if name == 'crash' else WireOrderError
                with patch('recovery.atomic_json',side_effect=write),self.assertRaises(error):
                    self.collect(folder,cfg,self.sources,SimpleNamespace(plan_id=None))
                self.assertTrue((folder/'wire-order.json').is_file())
                self.assertEqual((folder/'approved-plan.json').is_file(),name == 'bad_readback')
                self.assertEqual(Model.return_value.translate.call_count,0)

    def test_legacy_sidecar_is_never_a_generic_witness(self):
        folder = self.work/'TEST_ONLY-unrelated'
        folder.mkdir()
        chain = Chain(self.work,folder.name)
        with chain.locked(create=True):
            cfg = {k:v for k,v in self.config.items() if k!='wire_order_schema'}
            index = chain.begin(folder,cfg)
            atomic_json(folder/'approved-plan.json',self.plan)
            chain.finish(index,folder)
        atomic_json(chain.directory/(self.plan['plan_id']+'.wire.json'),
                    {'plan_id':self.plan['plan_id'],'wire':self.sources})
        index = chain.verify()
        self.assertIsNone(chain.wire_order(index,self.plan,online=False))
        self.assertIsNone(chain.wire_order(index,self.plan,online=True))
