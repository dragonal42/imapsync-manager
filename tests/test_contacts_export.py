import asyncio
import copy
from email.message import EmailMessage
from unittest.mock import AsyncMock

import pytest

import main
import sender_export
from contacts_export import recipients, enrich_contacts, vcards, validate_contacts
from test_sender_export import Mailbox
from test_tenants import env, client


def sample_message():
    message = EmailMessage()
    message['From'] = 'Sender <owner@example.org>'
    message['To'] = 'Alice Dupont <alice@example.org>, "Martin, Jean" <jean@example.org>'
    message['Cc'] = 'Hidden <cc@example.org>'
    message.set_content('Bonjour Alice,\n\nEmail: owner@example.org\nSociété: Ma société\nTél: 01 22 33 44 55\n\n'
                        '> Email: alice@example.org\n> Société: Société Alice\n> Tél: +33 6 11 22 33 44')
    card = ('BEGIN:VCARD\r\nVERSION:4.0\r\nFN:Jean Martin\r\nN:Martin;Jean;;;\r\n'
            'ORG:Société Exemple\r\nEMAIL:jean@example.org\r\nTEL;VALUE=text:+33 1 11 22 33 44\r\nEND:VCARD\r\n'
            'BEGIN:VCARD\r\nVERSION:4.0\r\nFN:Someone else\r\nEMAIL:stranger@example.org\r\nEND:VCARD\r\n')
    message.add_attachment(card.encode(), maintype='text', subtype='vcard', filename='contacts.vcf')
    return message.as_bytes()


def test_extraction_never_assigns_own_signature_or_cc_to_contact():
    raw = sample_message()
    targets = recipients(raw, set())
    assert set(targets) == {'alice@example.org', 'jean@example.org'}
    assert targets['alice@example.org']['first_name'] == ''
    assert targets['jean@example.org']['first_name'] == 'Jean'
    extra = enrich_contacts(raw, set(targets))
    assert set(extra) == set(targets)
    assert extra['alice@example.org']['company'] == 'Société Alice'
    assert extra['alice@example.org']['phone'] == '+33 6 11 22 33 44'
    assert extra['jean@example.org']['last_name'] == 'Martin'
    assert extra['jean@example.org']['company'] == 'Société Exemple'
    assert '01 22 33 44 55' not in str(extra)
    assert recipients(raw, {'alice@example.org'}).keys() == {'jean@example.org'}


def test_vcard_roundtrip_escapes_utf8_folds_and_rejects_injection():
    from contacts_export import card_contacts
    row = dict(email='a@example.org', display_name='É' * 100, first_name='Alain', last_name='Dupont',
               company='Exemple; Société, SA', phone='+33 6 11 22 33 44')
    data = vcards([row])
    assert data.startswith(b'BEGIN:VCARD\r\nVERSION:4.0\r\n')
    assert all(len(line) <= 75 for line in data.split(b'\r\n'))
    assert b'ORG:Exemple\\; Soci' in data
    restored = card_contacts(data.decode(), {'a@example.org'})['a@example.org']
    assert restored['display_name'] == row['display_name']
    assert restored['company'] == row['company']
    assert restored['first_name'] == row['first_name']
    with pytest.raises(ValueError):
        vcards([{**row, 'company': 'bad\r\nEND:VCARD'}])
    with pytest.raises(ValueError):
        validate_contacts([row, row])


def test_advanced_inventory_uses_peek_size_limit_and_never_changes_messages(monkeypatch):
    mailbox = Mailbox()
    raw = sample_message()
    def uid(command, *args):
        mailbox.calls.append((command, args))
        if command == 'SEARCH':
            return 'OK', [b'42 43']
        if args[1] == '(BODY.PEEK[HEADER.FIELDS (TO)])':
            return 'OK', [(b'42', b'To: Alice Dupont <alice@example.org>, Jean <jean@example.org>\r\n\r\n')]
        if args[1] == '(RFC822.SIZE)':
            return 'OK', [b'42 (RFC822.SIZE ' + (str(len(raw)).encode() if args[0] == b'42' else b'900000') + b')']
        assert args == (b'42', '(BODY.PEEK[])')
        return 'OK', [(b'42', raw)]
    mailbox.uid = uid
    monkeypatch.setattr(sender_export.imaplib, 'IMAP4_SSL', lambda *args, **kwargs: mailbox)
    account = dict(host1='mail', user1='owner', pass1='secret', sent_limit=2, contact_export=True)
    contacts, count = asyncio.run(sender_export.extract_senders(account, set(), {'cancelled': False}, lambda _: None))
    assert count == 2 and account['contact_bodies_skipped'] == 1
    assert {row['email'] for row in contacts} == {'alice@example.org', 'jean@example.org'}
    assert not any(command in {'STORE', 'COPY', 'EXPUNGE'} for command, _ in mailbox.calls)
    assert mailbox.calls[-1][0] == 'LOGOUT'


@pytest.mark.parametrize("format", ["vcard", "csv"])
def test_contact_run_download_isolated_and_editable(env, monkeypatch, format):
    async def extract(account, whitelist, active, progress):
        assert account['contact_export'] and 'host2' not in account
        return [dict(email='alice@example.org', display_name='Alice', first_name='', last_name='',
                     company='', phone='', source='En-tête To')], 1
    monkeypatch.setattr(main, 'extract_senders', extract)
    alice = client('alice@example.com')
    result = alice.post('/cgi-bin/imapsync', data={'action': 'contacts', 'host1': 'mail', 'user1': 'owner', 'password1': 'secret'})
    assert result.status_code == 200
    run_id = result.json()['run_id']
    run = alice.get('/api/logs/' + run_id).json()
    assert run['contact_export'] and run['finished']
    endpoint = '/manual/contacts/' + run_id + '/' + format
    import json
    payload = {'contacts': json.dumps([{**run['contacts'][0], 'company': 'Corrected'}])}
    assert client('bob@example.com').post(endpoint, data=payload).status_code in {403, 404}
    download = alice.post(endpoint, data=payload)
    assert download.status_code == 200 and 'Corrected' in download.text
    assert download.headers['content-type'].startswith('text/csv' if format == 'csv' else 'text/vcard')
    assert download.headers['cache-control'] == 'no-store'
    assert ('contacts.csv' if format == 'csv' else 'contacts.vcf') in download.headers['content-disposition']
    assert main.load_config()['runs'][-1]['contacts'][0]['company'] == ''
    assert alice.post(endpoint, data={'contacts':'bad JSON'}).status_code == 400


@pytest.mark.parametrize('wrapped', ["'Miliano Stéphane'", '"Miliano Stéphane"', '«Miliano Stéphane»', '“Miliano Stéphane”'])
def test_names_lose_surrounding_quotes_without_damaging_internal_apostrophes(wrapped):
    from contacts_export import name_fields, clean_name
    assert name_fields(wrapped)['display_name'] == 'Miliano Stéphane'
    assert clean_name("D'Angelo") == "D'Angelo"
    row = dict(email='name@example.org', display_name=wrapped, first_name="'Stéphane'", last_name="'Miliano'", company='', phone='')
    exported = vcards([row]).decode('utf-8')
    assert 'FN:Miliano Stéphane' in exported
    assert 'N:Miliano;Stéphane;;;' in exported


def test_contacts_keep_newest_name_and_message_order(monkeypatch):
    mailbox = Mailbox()
    def message(to):
        mail = EmailMessage()
        mail['To'] = to
        mail.set_content('Bonjour')
        return mail.as_bytes()
    messages = {b'2': message('Ancien nom <same@example.org>, Ancien <old@example.org>'),
                b'9': message('Nouveau nom <same@example.org>, Récent <recent@example.org>')}
    def uid(command, *args):
        mailbox.calls.append((command, args))
        if command == 'SEARCH':
            return 'OK', [b'2 9']
        raw = messages[args[0]]
        if args[1] == '(RFC822.SIZE)':
            return 'OK', [b'1 (RFC822.SIZE ' + str(len(raw)).encode() + b')']
        assert args[1] == '(BODY.PEEK[])'
        return 'OK', [(b'1', raw)]
    mailbox.uid = uid
    monkeypatch.setattr(sender_export.imaplib, 'IMAP4_SSL', lambda *a, **kw: mailbox)
    rows, count = asyncio.run(sender_export.extract_senders(
        dict(host1='mail', user1='owner', pass1='secret', contact_export=True), set(), {'cancelled': False}, lambda _: None))
    assert count == 2
    assert [row['email'] for row in rows] == ['same@example.org', 'recent@example.org', 'old@example.org']
    assert rows[0]['display_name'] == 'Nouveau nom'
    assert [args[0] for cmd, args in mailbox.calls if cmd == 'FETCH' and args[1] == '(BODY.PEEK[])'] == [b'9', b'2']


def test_outlook_csv_preserves_email_only_names_accents_and_quoted_fields():
    import csv
    import io
    from contacts_export import outlook_csv
    rows = [dict(email='loickmarinhoperron@raasc.fr'),
            dict(email='clajoinie@raasc.fr', display_name='RAA - Cédric LAJOINIE', company='Société, "Test"', phone='+33 6 12 34 56 78'),
            dict(email='person@example.org', first_name='Stéphane', last_name='Miliano')]
    content = outlook_csv(rows)
    assert content.startswith(b'\xef\xbb\xbf')
    parsed = list(csv.DictReader(io.StringIO(content.decode('utf-8-sig'))))
    assert len(parsed) == 3
    assert parsed[0]['First Name'] == parsed[0]['E-mail Address'] == 'loickmarinhoperron@raasc.fr'
    assert parsed[1]['First Name'] == 'RAA - Cédric LAJOINIE'
    assert parsed[1]['Company'] == 'Société, "Test"'
    assert parsed[1]['Mobile Phone'] == '+33 6 12 34 56 78'
    assert parsed[2]['First Name'] == 'Stéphane' and parsed[2]['Last Name'] == 'Miliano'
    assert 'N:;loickmarinhoperron@raasc.fr;;;' in vcards([rows[0]]).decode()
