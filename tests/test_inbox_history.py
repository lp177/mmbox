"""Offline regression checks for receipt-driven local inbox reads."""
import contextlib
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import mmbox


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.session_log, self.machine_log = [], []
        self.session_state, self.machine_state = {}, {}
        self.local = SimpleNamespace(log=lambda: self.session_log,
                                     load=lambda name, default: self.session_state)
        machine = SimpleNamespace(log=lambda: self.machine_log,
                                  load=lambda name, default: self.machine_state)
        self.boxes = [SimpleNamespace(role='session', local=self.local),
                      SimpleNamespace(role='machine', local=machine)]
        patches = [
            patch.object(mmbox, 'Me', return_value=self.boxes[0]),
            patch.object(mmbox, 'boxes_of', side_effect=lambda me, which: [
                b for b in self.boxes if which == 'all' or b.role == which]),
            patch.object(mmbox, 'peers_load', return_value={
                'sender': {'alias': 'sender', 'rights': 'execute'},
                'original': {'alias': 'original', 'rights': 'ask'}}),
            patch.object(mmbox, 'host_facts', return_value={}),
            patch.object(mmbox, 'fetch_new', side_effect=AssertionError('must not consume messages')),
            patch.object(mmbox, 'fetch_chan', side_effect=AssertionError('must not read the service')),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def entry(self, mid, status='execute', payload=True):
        return dict(id=mid, dir='in', peer='sender', status=status, at=mid,
                    payload=dict(body='hello $(do not execute) — reçu', kind='task') if payload else None,
                    reason='bad signature' if status == 'rejected' else None)

    def read(self, ids=None, box='all', count=50, all_=True):
        out = io.StringIO()
        args = SimpleNamespace(ids=ids, all=all_, box=box, n=count, json=True)
        with contextlib.redirect_stdout(out):
            mmbox.cmd_inbox(args, self.local)
        return json.loads(out.getvalue())

    def test_ids_find_old_messages_in_both_boxes_and_ignore_last_n_limit(self):
        self.session_log[:] = [self.entry(f'{i:03}') for i in range(80)]
        self.machine_log.append(self.entry('machine'))
        found = self.read(['000', 'machine'], count=1)
        self.assertEqual([(e['id'], e['box']) for e in found], [('000', 'session'), ('machine', 'machine')])
        self.assertEqual(found[0]['payload']['body'], 'hello $(do not execute) — reçu')
        self.assertEqual([e['id'] for e in self.read(count=1)], ['machine'])

    def test_handled_state_is_separate_from_rights_and_is_not_changed(self):
        self.session_log.append(self.entry('done'))
        self.session_state['handled'] = {'done': 'archived'}
        before = json.dumps(self.session_state)
        item = self.read(['done'])[0]
        self.assertEqual((item['status'], item['handled']), ('execute', 'archived'))
        self.assertEqual(before, json.dumps(self.session_state))

    def test_rejected_item_without_payload_keeps_reason(self):
        self.machine_log.append(self.entry('rejected', 'rejected', False))
        item = self.read(['rejected'])[0]
        self.assertIsNone(item['payload'])
        self.assertEqual((item['status'], item['reason']), ('rejected', 'bad signature'))

    def test_forward_uses_original_senders_rights_not_relayers(self):
        entry = self.entry('forward', 'forwarded')
        entry['payload']['forwarded'] = {'original': {'from': 'original'}}
        self.machine_log.append(entry)
        self.assertEqual(self.read(['forward'])[0]['orig_rights'], 'ask')
        entry['payload']['forwarded']['original']['from'] = 'unknown'
        self.assertEqual(self.read(['forward'])[0]['orig_rights'], 'ask')

    def test_missing_ids_or_wrong_box_fail_instead_of_reporting_empty_inbox(self):
        self.machine_log.append(self.entry('machine'))
        for ids, box in [(['missing'], 'all'), (['machine'], 'session'), (['machine', 'missing'], 'all')]:
            with self.subTest(ids=ids, box=box), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.read(ids, box=box)

    def test_targeted_read_cannot_consume_live_mail(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.read(['id'], all_=False)

    def test_sent_message_does_not_satisfy_received_id_lookup(self):
        sent = self.entry('sent')
        sent['dir'] = 'out'
        self.session_log.append(sent)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.read(['sent'])


if __name__ == '__main__':
    unittest.main()
