"""
Who the e-mail import gives the password to (issue #718).

imaplib encrypts without looking at the certificate unless it is told to.
A mock cannot show whether it was: these tests run a mail server of their
own on this machine, with a certificate made for the occasion, and look at
what arrived there.
"""

import datetime
import ipaddress
import json
import os
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import unittest
import unittest.mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, REPO_ROOT)

from i18n import _  # noqa: E402
from tt import TimeTracker as tracker_module  # noqa: E402
from tt.TimeTracker import TimeTracker  # noqa: E402

MAIL = b"Subject: Angebot Halle 3\r\n\r\nBitte bis Freitag.\r\n"
PASSWORD = 'made-up-password'
DAY = datetime.timedelta(days=1)


def _name(text):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])


def _pem(certificate):
    return certificate.public_bytes(serialization.Encoding.PEM)


def make_certificate(name, issuer=None, issuer_key=None, authority=False,
                     host='localhost', expired=False, bare=False):
    """
    :param issuer: The certificate of whoever signs it, None for self-signed.
    :param host: What it is issued for.
    :param bare: Without the extensions that only say what it is meant for,
                 as `openssl req -x509` makes them.
    :return: (certificate, private key)
    """
    key = ec.generate_private_key(ec.SECP256R1())
    signer = issuer_key or key
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(name))
        .issuer_name(issuer.subject if issuer else _name(name))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - 20 * DAY)
        .not_valid_after(now - 10 * DAY if expired else now + 10 * DAY)
        .add_extension(x509.BasicConstraints(ca=authority, path_length=None), True))
    if not bare:
        builder = (
            builder
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(
                key.public_key()), False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                signer.public_key()), False)
            .add_extension(x509.KeyUsage(
                digital_signature=True, key_cert_sign=authority, crl_sign=authority,
                content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False,
                encipher_only=False, decipher_only=False), True))
    if not authority:
        names = [x509.DNSName(host)]
        if host == 'localhost':
            names.append(x509.IPAddress(ipaddress.ip_address('127.0.0.1')))
        builder = (builder
                   .add_extension(x509.SubjectAlternativeName(names), False)
                   .add_extension(x509.ExtendedKeyUsage(
                       [ExtendedKeyUsageOID.SERVER_AUTH]), False))
    return builder.sign(signer, hashes.SHA256()), key


class MailServer:
    """As much of an IMAP server as the import talks to, holding one mail."""

    def __init__(self, folder, certificate, key):
        path = os.path.join(folder, 'server.pem')
        with open(path, 'wb') as f:
            f.write(_pem(certificate) + key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()))
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(path)
        self.received = b''
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.listener.settimeout(10)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            raw, _address = self.listener.accept()
            raw.settimeout(10)
            with raw, self.context.wrap_socket(raw, server_side=True) as peer:
                peer.sendall(b'* OK ready\r\n')
                for line in peer.makefile('rb'):
                    self.received += line
                    tag, command = line.split()[:2]
                    peer.sendall(self._answer(command.upper())
                                 + tag + b' OK done\r\n')
                    if command.upper() == b'LOGOUT':
                        return
        except OSError:
            pass        # refused by the client, which is what most tests want

    def _answer(self, command):
        return {
            b'CAPABILITY': b'* CAPABILITY IMAP4REV1\r\n',
            b'SELECT': b'* 1 EXISTS\r\n',
            b'SEARCH': b'* SEARCH 1\r\n',
            b'FETCH': b'* 1 FETCH (RFC822 {%d}\r\n%s)\r\n' % (len(MAIL), MAIL),
            b'LOGOUT': b'* BYE\r\n',
        }.get(command, b'')

    def close(self):
        self.thread.join(10)
        self.listener.close()


class TestWhoGetsThePassword(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.authority, cls.authority_key = make_certificate(
            'Authority of this test', authority=True)

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.folder)
        self.tracker = TimeTracker(file_path=os.path.join(self.folder, 'data.json'))

    def write(self, name, *certificates):
        path = os.path.join(self.folder, name)
        with open(path, 'wb') as f:
            f.write(b''.join(_pem(c) for c in certificates))
        return path

    def trust(self, *certificates):
        """As if certifi's list held these."""
        patched = unittest.mock.patch.object(
            tracker_module.certifi, 'where',
            return_value=self.write('list.pem', *certificates))
        patched.start()
        self.addCleanup(patched.stop)

    def signed(self, **kwargs):
        return make_certificate('mail server', self.authority, self.authority_key,
                                **kwargs)

    def fetch(self, certificate, key, address='localhost'):
        """Runs the import against a server with this certificate."""
        server = MailServer(self.folder, certificate, key)
        with open('config.json', 'w', encoding='utf-8') as f:
            json.dump({'email': {'enabled': True, 'imap_server': address,
                                 'imap_port': server.port, 'user': 'somebody',
                                 'password': PASSWORD, 'use_ssl': True}}, f)
        result = self.tracker.fetch_emails_to_tasks()
        server.close()
        return result, server.received

    def assert_refused(self, outcome, reason):
        (count, error), received = outcome
        self.assertEqual(received, b'', 'something was sent to that server')
        self.assertEqual(count, 0)
        self.assertIn(_("The server's certificate could not be verified."), error)
        self.assertIn(reason, error)

    # -- refused ----------------------------------------------------------

    def test_not_to_a_server_with_a_certificate_it_made_itself(self):
        self.trust(self.authority)
        self.assert_refused(self.fetch(*make_certificate('mail server')),
                            'self-signed certificate')

    def test_nor_to_one_vouched_for_by_nobody_we_know(self):
        unknown, unknown_key = make_certificate('Somebody', authority=True)
        self.trust(self.authority)
        self.assert_refused(
            self.fetch(*make_certificate('mail server', unknown, unknown_key)),
            'unable to get local issuer certificate')

    def test_nor_when_the_certificate_is_for_another_name(self):
        self.trust(self.authority)
        self.assert_refused(self.fetch(*self.signed(host='mail.example.com')),
                            'localhost')

    def test_nor_when_it_has_expired(self):
        self.trust(self.authority)
        self.assert_refused(self.fetch(*self.signed(expired=True)), 'expired')

    # -- accepted ---------------------------------------------------------

    def assert_imported(self, outcome):
        (count, error), received = outcome
        self.assertEqual((count, error), (1, None))
        self.assertIn(PASSWORD.encode(), received)
        tasks = self.tracker.list_tasks(main_project_name=TimeTracker.HIDDEN_PROJECT)
        self.assertEqual([t['task_name'] for t in tasks], ['Angebot Halle 3'])

    def test_a_valid_certificate_works(self):
        self.trust(self.authority)
        self.assert_imported(self.fetch(*self.signed()))

    def test_and_so_does_an_address_in_numbers(self):
        self.trust(self.authority)
        self.assert_imported(self.fetch(*self.signed(), address='127.0.0.1'))

    def test_an_authority_only_the_system_knows_counts_as_well(self):
        """A company's own, say. certifi's list is added, not put in its place."""
        path = self.write('company.pem', self.authority)
        with unittest.mock.patch.dict(os.environ, {'SSL_CERT_FILE': path}):
            self.assert_imported(self.fetch(*self.signed()))

    def test_a_self_signed_certificate_can_be_named_the_same_way(self):
        """The way out README.md gives for a mail server that has one."""
        certificate, key = make_certificate('mail server')
        path = self.write('own.pem', certificate)
        with unittest.mock.patch.dict(os.environ, {'SSL_CERT_FILE': path}):
            self.assert_imported(self.fetch(certificate, key))

    def test_a_companys_certificates_need_no_formalities(self):
        """
        Python 3.13 and later turn these away by default, with a message
        nobody can act on: "CA cert does not include key usage extension".
        """
        authority, authority_key = make_certificate('Company', authority=True, bare=True)
        self.trust(authority)
        self.assert_imported(self.fetch(*make_certificate(
            'mail server', authority, authority_key, bare=True)))

    def test_the_servers_own_certificate_is_enough_without_its_authority(self):
        certificate, key = self.signed()
        self.trust(certificate)
        self.assert_imported(self.fetch(certificate, key))

    def test_but_naming_it_does_not_make_up_for_a_wrong_name(self):
        certificate, key = self.signed(host='mail.example.com')
        self.trust(certificate)
        self.assert_refused(self.fetch(certificate, key), 'localhost')

    def test_a_damaged_entry_in_the_systems_list_does_not_stop_the_import(self):
        self.trust(self.authority)
        with unittest.mock.patch.object(ssl.SSLContext, 'load_default_certs',
                                        side_effect=ssl.SSLError('not enough data')):
            self.assert_imported(self.fetch(*self.signed()))

    def test_without_certifi_the_systems_list_decides(self):
        path = self.write('company.pem', self.authority)
        missing = os.path.join(self.folder, 'not there.pem')
        for name, value in (('certifi', None),
                            ('certifi', unittest.mock.Mock(where=lambda: missing))):
            with self.subTest(value=value), \
                    unittest.mock.patch.object(tracker_module, name, value):
                self.assert_refused(self.fetch(*self.signed()), 'certificate')
                with unittest.mock.patch.dict(os.environ, {'SSL_CERT_FILE': path}):
                    (count, error), _received = self.fetch(*self.signed())
                self.assertEqual((count, error), (1, None))

    # -- what it rests on -------------------------------------------------

    def test_certifis_real_list_is_there_and_loaded(self):
        """The Python from python.org has no other one on macOS."""
        with unittest.mock.patch.dict(os.environ, {
                'SSL_CERT_FILE': os.path.join(self.folder, 'none')}):
            context = TimeTracker._mail_tls_context()
        self.assertGreater(context.cert_store_stats()['x509_ca'], 50)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_the_windows_build_takes_that_list_along(self):
        with open(os.path.join(REPO_ROOT, 'TimeControl.spec'), encoding='utf-8') as f:
            self.assertIn("collect_data_files('certifi')", f.read())


if __name__ == '__main__':
    unittest.main()
