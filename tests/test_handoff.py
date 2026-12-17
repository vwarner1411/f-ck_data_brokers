"""Mail carried by another program: an assistant's mail connector sends what waits to go and brings the replies back
as files. The tool's own rules still decide what goes and what a reply means."""

import contextlib
import io
import json
import tempfile
from email.message import EmailMessage
from pathlib import Path

from fuck_data_brokers import cli, clock, errors, handoff, inbound, storage, tracker

from .support import FdbCase


class HandoffTests(FdbCase):
    def setUp(self):
        super().setUp()
        self.mail = tempfile.TemporaryDirectory()
        self.addCleanup(self.mail.cleanup)

    def save(self, name, value):
        Path(self.mail.name, name).write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())

    def command(self, *words):
        storage.save(self.state)
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            code = cli.main(list(words))
        self.state = storage.load()
        return code, shown.getvalue()

    def test_first_letters_wait_for_the_persons_answer_to_the_warning(self):
        self.person()
        tracker.prepare(self.state, 3)
        out = handoff.waiting(self.state)
        self.assertEqual(out['send'], [], 'a carrier is handed no first letter the person has not agreed to')
        self.assertIn(tracker.LETTERS_WARNING, out['new_letters_held'])
        tracker.accept_letters_warning(self.state)
        out = handoff.waiting(self.state, 2)
        self.assertEqual(len(out['send']), 2, 'the limit counts first letters, as it does for send')
        self.assertNotIn('new_letters_held', out)
        self.assertEqual(out['from'], 'avery@example.com')

    def test_what_is_handed_over_is_the_letter_as_written_and_sent_records_it(self):
        self.person()
        request = tracker.prepare(self.state, 1)[0]
        tracker.accept_letters_warning(self.state)
        code, shown = self.command('outbox')
        item = json.loads(shown)['send'][0]
        self.assertEqual((code, item['record'], item['subject'], item['body']), (0, request['ref'], request['subject'], request['body']))
        self.assertEqual(item['to'], self.state['brokers'][request['broker']]['email'])
        self.assertEqual(self.state['requests'][request['ref']]['state'], 'draft', 'looking at the outbox sends and records nothing')
        self.command('sent', item['record'])
        self.assertEqual(self.state['requests'][request['ref']]['state'], 'sent')
        self.assertEqual(json.loads(self.command('outbox')[1])['send'], [], 'a letter recorded as sent is never handed over again')

    def test_a_follow_up_is_recorded_by_its_own_label(self):
        request = self.sent_request()
        inbound.replies.read_reply(self.state, request['ref'], 'Please send a copy of your government-issued photo ID to verify your identity.')
        waiting = handoff.waiting(self.state)['send']
        self.assertEqual(len(waiting), 1)
        self.assertEqual(waiting[0]['record'].split(':')[0], request['ref'])
        self.assertIn(':', waiting[0]['record'], 'a follow-up names which email went, so "sent" records that one only')
        self.assertEqual(tracker.record_sent(self.state, [waiting[0]['record']]), [request['ref'] + ' (' + waiting[0]['record'].split(':')[1] + ')'])
        self.assertEqual(handoff.waiting(self.state)['send'], [])

    def test_a_company_an_assistant_added_is_not_handed_over(self):
        self.person()
        tracker.accept_letters_warning(self.state)
        from fuck_data_brokers import roster
        roster.add_broker(self.state, 'Unchecked Broker', 'privacy@unchecked.example.com', by_assistant=True)
        tracker.prepare(self.state, 1, 'Unchecked')
        out = handoff.waiting(self.state)
        self.assertEqual(out['send'], [])
        self.assertEqual(out['not_sent'], ['Unchecked Broker'])

    def test_a_per_broker_address_is_never_swapped_for_the_one_mailbox(self):
        self.person()
        self.state['profile']['alias_domain'] = 'optout.example.com'
        with self.assertRaises(errors.Oops):
            handoff.waiting(self.state)

    def test_the_searches_cover_references_bounces_and_open_brokers_domains(self):
        self.person()
        self.assertEqual(handoff.wanted(self.state)['searches'], [], 'nothing went out, so nothing is looked for')
        for request in tracker.prepare(self.state, 30):
            tracker.mark_sent(self.state, [request['ref']])
        done = next(iter(self.state['requests'].values()))
        done['state'] = 'done'
        out = handoff.wanted(self.state)
        gone = self.state['brokers'][done['broker']]['email'].split('@')[1].lower()
        everything = ' '.join(out['searches'])
        self.assertIn('subject:req', out['searches'][0])
        self.assertIn('mailer-daemon', out['searches'][1])
        self.assertIn('broker2.example.com', everything)
        self.assertNotIn(gone + ' ', everything.replace(')', ' '), 'a broker that answered for good is no longer searched for')
        self.assertIn('zendesk.com', everything, 'privacy-request platforms answer for brokers')
        self.assertTrue(all(search.count(' OR ') < handoff.AT_ONCE for search in out['searches']), 'no search line longer than a search box takes')
        self.assertTrue(all(search.startswith('in:anywhere after:' + out['since'].replace('-', '/') + ' -from:me ') for search in out['searches']), 'spam is searched too, and your own letters are not')
        self.assertEqual(self.command('inbox', '--wanted')[1].count('subject:req'), 1)

    def test_the_search_starts_from_the_last_reading_not_from_the_first_letter(self):
        request = self.sent_request()
        request['sent_at'] = clock.now() - 90 * clock.DAY
        self.assertEqual(handoff.wanted(self.state)['since'], clock.day(request['sent_at'] - clock.DAY))
        self.state['handoff_read'] = clock.now()
        self.assertEqual(handoff.wanted(self.state)['since'], clock.day(clock.now() - handoff.OVERLAP - clock.DAY))

    def test_saved_replies_are_read_by_the_rules_of_the_mailbox(self):
        request = self.sent_request()
        broker = self.state['brokers'][request['broker']]
        domain = broker['email'].split('@')[1].lower()
        self.save('1.json', {'id': 'm1', 'from': 'Thief <thief@collector.example.net>', 'subject': 'Re: ' + request['subject'], 'date': '1765000000000', 'body': 'We have deleted your personal information.'})
        self.save('2.json', {'id': 'm2', 'from': 'privacy@' + domain, 'subject': 'Your account statement', 'date': str(clock.now() + 60), 'body': 'We have deleted your personal information.'})
        self.save('3.json', {'id': 'm3', 'from': 'Privacy Team <privacy@' + domain + '>', 'subject': 'Re: ' + request['subject'], 'date': '2026-12-15T10:00:00Z', 'body': 'We have deleted your personal information.'})
        self.save('0.json', {'id': 'm0', 'from': 'privacy@' + domain, 'subject': 'Your account statement', 'date': str(clock.now() - 30 * clock.DAY), 'body': 'Thank you for your order.'})
        self.save('notes.txt', b'not mail')
        self.save('broken.json', b'{not json')
        source = handoff.Folder(self.mail.name)
        found = inbound.inbox(self.state, source=source)
        self.assertEqual([item['kind'] for item in found], ['stranger', 'unconfirmed', 'done'], 'only the broker\'s own address naming the request is acted on')
        self.assertEqual(request['state'], 'done')
        self.assertEqual(source.skipped, ['broken.json'])
        self.assertNotIn('<m0@connector.invalid>', self.state['read'], 'mail from before the letter went out is no answer to it, and is not read')
        self.assertEqual(inbound.inbox(self.state, source=handoff.Folder(self.mail.name)), [], 'a message saved again is not read twice')

    def test_a_raw_message_is_read_as_it_is_and_a_failed_sender_check_changes_nothing(self):
        request = self.sent_request()
        domain = self.state['brokers'][request['broker']]['email'].split('@')[1].lower()
        message = EmailMessage()
        message['From'], message['Subject'], message['Message-ID'] = 'privacy@' + domain, 'Re: ' + request['subject'], '<raw@x.example>'
        message.set_content('We have deleted your personal information.')
        self.save('forged.json', {'id': 'f1', 'from': 'privacy@' + domain, 'subject': 'Re: ' + request['subject'], 'authentication_results': 'mx.example.com; dmarc=fail', 'body': 'We have deleted your personal information.'})
        found = inbound.inbox(self.state, source=handoff.Folder(self.mail.name))
        self.assertEqual([item['kind'] for item in found], ['unconfirmed'])
        self.assertEqual(request['state'], 'sent')
        self.save('real.eml', bytes(message))
        self.assertEqual([item['kind'] for item in inbound.inbox(self.state, source=handoff.Folder(self.mail.name))], ['done'])

    def test_nothing_in_a_saved_value_can_start_a_header_of_its_own(self):
        raw = handoff.as_mail({'id': 'a b<c>\n9', 'from': 'x@collector.example.net', 'subject': 'Hello\nFrom: privacy@broker1.example.com\nAuthentication-Results: dmarc=pass', 'body': 'text'})
        import email, email.policy
        message = email.message_from_bytes(raw, policy=email.policy.default)
        self.assertEqual(message.get_all('From'), ['x@collector.example.net'])
        self.assertIsNone(message['Authentication-Results'])
        self.assertEqual(message['Message-ID'], '<abc9@connector.invalid>')

    def test_the_inbox_command_reads_a_folder_and_remembers_when(self):
        request = self.sent_request()
        domain = self.state['brokers'][request['broker']]['email'].split('@')[1].lower()
        self.save('1.json', {'id': 'm1', 'from': 'privacy@' + domain, 'subject': 'Re: ' + request['subject'], 'body': 'We have deleted your personal information.'})
        self.save('odd.json', ['not', 'a', 'message'])
        code, shown = self.command('inbox', '--from', self.mail.name)
        self.assertEqual(code, 0)
        self.assertIn('Example Broker', shown)
        self.assertIn('odd.json', shown, 'a file that is no message is named, not passed over in silence')
        self.assertEqual(self.state['requests'][request['ref']]['state'], 'done')
        self.assertAlmostEqual(self.state['handoff_read'], clock.now(), delta=5)
        code, shown = self.command('inbox', '--from', str(Path(self.mail.name, 'missing')))
        self.assertIn('no folder', shown)

    def test_dates_are_read_however_a_connector_writes_them(self):
        for value, stamp in (('1765000000', 1765000000), (1765000000000, 1765000000), ('Tue, 15 Dec 2026 10:00:00 +0000', 1797328800), ('2026-12-15T10:00:00.123Z', 1797328800), ('2026-12-15 10:00:00', 1797328800)):
            self.assertEqual(handoff.when(value), stamp, value)
        self.assertIsNone(handoff.when('last Tuesday'))
        self.assertIsNone(handoff.when(None))
