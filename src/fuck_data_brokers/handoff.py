"""Mail carried by another program. Where this computer cannot reach a mail server (a cloud session, a locked-down
network), an AI assistant's own mail connector can send what waits to go and bring back the replies. The tool still
decides what goes, to whom and in what words, and what a reply means; the carrier only moves mail.

    outbox              what "send" would send now, as JSON; the carrier sends each and records it with "sent"
    inbox --wanted      the mailbox searches that find mail about your requests, as JSON
    inbox --from DIR    read the messages the carrier saved in DIR, by the same rules as mail read from a mailbox
"""

import datetime
import email
import email.policy
import email.utils
import json
import re
from email.message import EmailMessage
from pathlib import Path

from . import addresses, clock, errors, inbound, person, tracker


AT_ONCE = 25  # domains in one search: a mailbox search box takes only so long a line
OVERLAP = 3 * clock.DAY  # looked at again each time: mail a provider delivered late, or freed from a filter
MOST_FILES, FILE_LIMIT = 2000, 24 * 1024 * 1024


def waiting(state, limit=20):
    """What "send" would send now: follow-ups first, then first letters up to the limit. First letters are held until
    the person has answered the warning, and so is anything for a company nobody has checked the address of."""
    profile = person.need_profile(state)
    if profile.get('alias_domain') or state.get('simplelogin'):
        raise errors.Oops('Your letters go from a per-broker address or through SimpleLogin, and a mail connector writes only from your one mailbox. Use "send".')
    first = not tracker.needs_letters_warning(state)
    items = tracker.send_queue(state, max(0, limit), first_letters=first)
    out = {'from': profile['email'],
           'send': [{'record': item['ref'] + ('' if item['label'] == 'request' else ':' + item['label']), 'broker': item['broker'], 'to': item['to'], 'subject': item['subject'], 'body': item['body']} for item in items],
           'how': 'Send each as plain text from the address in "from", to exactly the address in "to", with the subject and body unchanged. '
                  'Straight after each one is accepted, run: sent RECORD. Send nothing that is not in this list.'}
    if tracker.held(state):
        out.update(not_sent=sorted(set(tracker.held(state).values())), why=tracker.HELD)
    if not first and any(item['label'] == 'request' for item in tracker.send_queue(state, max(0, limit))):
        out['new_letters_held'] = tracker.LETTERS_WARNING + ' The person has not agreed yet, so first letters are not in this list.'
    return out


def wanted(state):
    """The searches that find mail about the requests, written the way Gmail's search box takes them: mail whose subject
    carries a reference, bounces, and mail from the domain of a broker with an open request or from a privacy-request
    platform. Everything found is still read by the rules of inbox; a search only decides what is looked at."""
    profile = person.need_profile(state)
    own = {address.split('@')[-1].lower() for address in person.own_emails(profile)}
    sent = {ref: r for ref, r in state['requests'].items() if r['sent_at'] and r['state'] != 'draft'}
    if not sent:
        return {'searches': [], 'note': 'No letter has gone out yet, so there is no reply to look for.'}
    domains = {addresses.email_domain(state['brokers'][r['broker']].get('email')) for r in sent.values() if r['state'] not in inbound.CLOSED}
    domains = sorted({d for d in domains if d and d not in inbound.SHARED_MAIL | own} | set(inbound.PLATFORMS))
    since = max(min(r['sent_at'] for r in sent.values()), int(state.get('handoff_read') or 0) - OVERLAP) - clock.DAY
    start = 'in:anywhere after:' + clock.day(since).replace('-', '/') + ' -from:me '
    return {'since': clock.day(since),
            'searches': [start + 'subject:req', start + 'from:(mailer-daemon OR postmaster)']
                        + [start + 'from:(' + ' OR '.join(domains[n:n + AT_ONCE]) + ')' for n in range(0, len(domains), AT_ONCE)],
            'how': 'Save each message found as one file in an empty folder, then run: inbox --from FOLDER. A file is the raw message (.eml), or .json with '
                   '"id", "from", "subject", "date", "body" and, when the mailbox shows them, "message_id", "in_reply_to", "references" and "authentication_results". '
                   'Copy every value as the mailbox gives it, the whole body included. A message saved before is not read twice. '
                   'A connector may not show mail filed as spam; the person looks there themselves.'}


def when(value):
    """A date as a connector may give it: seconds or milliseconds since 1970, a mail Date line, or an ISO date."""
    text = str(value or '').strip()
    try:
        if re.fullmatch(r'\d+(?:\.\d+)?', text):
            stamp = float(text)
            return stamp / 1000 if stamp > 1e11 else stamp
        try:
            return email.utils.parsedate_to_datetime(text).timestamp()
        except (TypeError, ValueError):
            date = datetime.datetime.fromisoformat(re.sub(r'\.\d+', '', text).replace('Z', '+00:00'))
            return (date if date.tzinfo else date.replace(tzinfo=datetime.timezone.utc)).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def as_mail(data):
    """A message as a connector shows it, written back as a mail, so it is read exactly as a downloaded one is. Each
    header is one line: nothing in a value can start a header of its own."""
    if not isinstance(data, dict):
        raise ValueError('not a message')
    line = lambda key: ' '.join(str(data.get(key) or '').split())[:2000]
    message = EmailMessage()
    for header, key in (('From', 'from'), ('Subject', 'subject'), ('In-Reply-To', 'in_reply_to'), ('References', 'references'), ('Authentication-Results', 'authentication_results')):
        if line(key):
            message[header] = line(key)
    number = re.sub(r'[^A-Za-z0-9._-]', '', line('id'))
    ident = line('message_id') or (number and '<' + number + '@connector.example>')  # the mailbox's own number for it tells it apart next time
    if ident:
        message['Message-ID'] = ident
    stamp = when(data.get('date'))
    if stamp:
        message['Date'] = email.utils.formatdate(stamp)
    if data.get('body'):
        message.set_content(str(data['body']))
    else:
        message.set_content(str(data.get('html') or ''), subtype='html')
    return message.as_bytes()


class Folder:
    """Messages a carrier saved, one file each, offered to inbox the way a mailbox offers them."""

    def __init__(self, path):
        self.path, self.skipped = Path(str(path)).expanduser(), []
        if not self.path.is_dir():
            raise errors.Oops('There is no folder at ' + str(path) + '. Nothing was read.')

    def messages(self, since=0):
        files = sorted(file for file in self.path.iterdir() if file.is_file() and file.suffix.lower() in ('.eml', '.json'))
        for file in files[:MOST_FILES]:
            try:  # one file nobody can read is named and passed over; the rest are still read
                if file.stat().st_size > FILE_LIMIT:
                    raise ValueError('too large')
                raw = file.read_bytes()
                if file.suffix.lower() == '.json':
                    raw = as_mail(json.loads(raw.decode('utf-8-sig')))
                head = email.message_from_bytes(raw, policy=email.policy.default)
                thread = ' '.join(str(value) for name in ('In-Reply-To', 'References') for value in head.get_all(name, ()))
                found = (str(head['From'] or ''), str(head['Subject'] or ''), str(head['Message-ID'] or ''), when(head['Date']), thread, lambda raw=raw: raw)
            except Exception:
                self.skipped.append(file.name)
                continue
            yield found
        self.skipped += [file.name for file in files[MOST_FILES:]]
