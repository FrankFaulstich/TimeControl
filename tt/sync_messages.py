"""
What a synchronisation error code means, in words.

Kept out of the interface for the reason update.py's should_check_for_updates
is: this is a decision, not a drawing, and putting it here lets it be tested
without a UI framework running. It imports nothing but the translator, so it
is safe to load even where the sync client itself is unavailable.

TRANSLATIONS
------------
The strings here are extracted into locale/timetracker.pot along with those in
sl/SL_Menu.py, tt/TimeTracker.py and update.py. See the Translations section
of the README for the command - a module left out of that list keeps working
and quietly stops being translated.
"""

from i18n import _

# The server would not take what this machine offered it. These codes differ
# only in which of its checks tripped, and say one thing to the person
# reading: this is a version mismatch or a bug rather than anything they did,
# and nothing will move until it is sorted out. The code travels with the
# message because it is the only part worth reporting onwards.
REJECTED_BY_SERVER = frozenset((
    'bad_json', 'ops_not_a_list', 'op_not_an_object', 'unknown_op',
    'bad_lc', 'bad_uid', 'bad_fields', 'method_not_allowed', 'unknown_action',
    # Signing in and redeeming an invitation both send this machine's id, and
    # the server refuses one that is not what device_identity() makes.
    'bad_device_uid',
    # The proof of work that goes along with a registration (issue #591). Each
    # is tried once more with a fresh challenge before anybody sees it, so
    # what reaches a screen is a client and a server that disagree about the
    # rules.
    'pow_invalid', 'pow_expired', 'pow_used',
))


# The failures after which a registration may have happened all the same: the
# server finishes its work whether or not anybody is left to hear about it.
# sync_client.UNANSWERED, repeated rather than imported so that this module
# keeps importing nothing but the translator; a test holds the two together.
UNANSWERED = frozenset(('timeout', 'unreachable', 'bad_response'))


def _messages():
    """
    The table, built per call so a language change is picked up.

    Every code here can genuinely reach a screen. Ones that cannot are left
    out on purpose: an entry for something unreachable is a claim about the
    system that nobody can check.
    """
    return {
        # --- the sign-in form ---
        'no_server': _("No server address is set. Enter one above and save it first."),
        'https_required': _("The address must start with https:// - a token sent over "
                            "plain HTTP could be read by anyone on the way."),
        'missing_credentials': _("Please enter both a username and a password."),
        'invalid_credentials': _("Wrong username or password."),
        # Not "in a minute": somebody can keep sign-in closed for as long as they
        # keep at it, and the one who can find out is whoever runs the server.
        'too_many_attempts': _("Too many sign-in attempts on the server. Try again later, "
                               "and tell whoever runs the server if it keeps happening."),

        # --- creating an account with an invitation (issue #588) ---
        'missing_invite': _("Please enter the invitation code you were given."),
        'invalid_invite': _("This invitation code is not valid, has expired or has already "
                            "been used. If you already created your account with it, sign "
                            "in above with the username and password you chose. If that "
                            "account has since been removed, ask whoever runs the server "
                            "for a new code."),
        'bad_username': _("A username is 3 to 32 characters: a-z or A-Z without accents, "
                          "digits, dots, underscores or hyphens - no spaces."),
        'weak_password': _("The password needs at least 12 characters."),
        'passwords_differ': _("The two passwords are not the same."),
        'username_taken': _("That username is already taken. Choose another - the invitation "
                            "code has not been used up."),
        'account_created_sign_in': _("Your account was created, but this device could not be "
                                     "signed in. Sign in above with the username and password "
                                     "you chose."),
        'io': _("The server could not store the account. The invitation code has not been "
                "used up - try again later, and tell whoever runs the server if it keeps "
                "happening."),
        'unconverted': _("The server cannot make new accounts until whoever runs it has "
                         "looked at it: its old list of accounts could not be converted. "
                         "The invitation code has not been used up."),
        'invite_lost': _("The server could not store the account, and the invitation code "
                         "was lost with it. Ask whoever runs the server for a new one."),

        # --- reaching the server, from anywhere ---
        'tls_failed': _("The server's certificate could not be verified."),
        'timeout': _("The server did not answer in time."),
        'unreachable': _("The server could not be reached. Check the address and your connection."),
        'bad_response': _("The address answered, but not like a TimeControl sync server. "
                          "Check that it points at the right directory."),
        'quota_exceeded': _("This account has used up its storage on the sync server, so "
                            "new changes are kept on this device until there is room. "
                            "Nothing is lost. A device that is fully synchronised frees "
                            "space on its next sync; if none is, ask whoever runs the "
                            "server to raise its limit."),
        'address_redirects': _("The address redirects somewhere else. Enter the address "
                               "it points to instead - this device will not follow a "
                               "redirect, because that could send its access token on "
                               "to an unencrypted one."),
        'not_installed': _("The server is reachable but has not been set up yet."),
        # Worded to be true on every screen that shows it: under a form, nothing
        # retries by itself, and "this one retries on its own" was not so.
        'busy': _("The server was occupied with another request. Try again in a moment - "
                  "background synchronisation does that by itself."),

        # --- the background sync, which the user was not looking at ---
        'not_signed_in': _("This device is not signed in to the server."),
        'invalid_token': _("This device is no longer signed in. Please sign in again."),
        'address_changed': _("The saved server address is not the one this device is "
                             "signed in to. Sign in again to start using it."),
        # --- end-to-end encryption, when this machine cannot take part ---
        'e2ee_locked': _("End-to-end encryption is switched on for this account, but "
                         "this device does not have the key yet. Enter the passphrase "
                         "in the settings."),
        'e2ee_wrong_passphrase': _("This passphrase does not open the encrypted data on "
                                   "the server, so it was not kept and nothing was "
                                   "sent with it. Check it and enter it again in the "
                                   "settings."),
        'e2ee_unchecked': _("The passphrase entered on this device has not been "
                            "compared with the server yet. Nothing is sent until "
                            "that has happened."),
        'e2ee_stale': _("The stored key does not belong to these settings - the salt "
                        "or the account has changed since it was made. Enter the "
                        "passphrase again in the settings."),
        'e2ee_no_salt': _("End-to-end encryption is switched on, but the settings "
                          "carry no salt to derive the key from. Copy config.json "
                          "from the device that has it."),
        'e2ee_sealed_but_off': _("The server holds encrypted data, but end-to-end "
                                 "encryption is switched off on this device. Nothing "
                                 "has been changed here. The settings say how to "
                                 "continue, under End-to-end encryption."),
        'e2ee_cannot_open': _("Encrypted data arrived that this device could not read. "
                              "Nothing has been changed here. Check that the passphrase "
                              "is the same one the other device uses."),
        'e2ee_unknown_key': _("Data arrived that was sealed with a key this device does "
                              "not have. Usually that means the passphrase was changed "
                              "on another device. Enter the new one here as well - "
                              "nothing has been changed or lost."),
        'e2ee_off': _("End-to-end encryption is switched off for this account."),
        'e2ee_wrong_device': _("The server says a change came from a different device "
                               "than the one that actually made it. Nothing has been "
                               "applied here. If this does not clear up, the server "
                               "is not doing what it should."),
        'e2ee_out_of_order': _("The server sent a change that had already been "
                               "received, or sent two of them the wrong way round. "
                               "Nothing has been applied here. If this does not clear "
                               "up, the server is not doing what it should."),

        # --- changing the passphrase ---
        'not_caught_up': _("This device has to be fully synchronised before the "
                           "passphrase can be changed, because the change is only "
                           "complete once the server has accepted a document sealed "
                           "with the new one. Let it synchronise and try again."),
        # The same from the server's side: another device has sent something.
        'not_at_head': _("This device has to be fully synchronised before the "
                         "passphrase can be changed, because the change is only "
                         "complete once the server has accepted a document sealed "
                         "with the new one. Let it synchronise and try again."),
        'passphrase_used_before': _("This passphrase has been used for this account "
                                    "before. Choose a new one: a device that knows "
                                    "both could not tell which one applies."),
        'not_newer': _("The server already holds a summary of exactly this state, so "
                       "the passphrase has not been changed. Change something on this "
                       "device, for example the note of a task, let it synchronise "
                       "and try again."),
        'passphrase_unchanged': _("That is the passphrase this account already uses."),
        'no_passphrase': _("Please enter a passphrase."),
        'nothing_to_seal': _("There is nothing to seal yet. Create a project first."),

        'local_io': _("The synchronisation files on this computer could not be written."),
        # Issue #654: a cycle that stopped at one of this machine's own locks.
        # Not recorded as a failure, and repeated a few seconds later.
        'local_busy': _("The synchronisation files on this computer were busy. "
                        "It will be tried again in a few seconds."),
        'snapshot_unavailable': _("The stored copy of the data could not be fetched from "
                                  "the server, so catching up had to stop."),
        # Both mean the same thing and neither clears itself: the batch is too
        # heavy for this server, and the queue will not drain until that
        # changes.
        'body_too_large': _("This machine tried to send more at once than the server "
                            "accepts. It will keep trying, but cannot get past this "
                            "on its own."),
        'too_many_ops': _("This machine tried to send more at once than the server "
                          "accepts. It will keep trying, but cannot get past this "
                          "on its own."),
    }


def _message(code, fallback):
    """
    One table, two headlines.

    The explanations are the same wherever a failure turns up. What to call an
    unrecognised one is not, which is what the two functions below supply.

    :param fallback: Wording for a code the table does not know, carrying a
                     {code} placeholder - for an unrecognised failure the code
                     is the only part worth passing on.
    """
    if code in REJECTED_BY_SERVER:
        return _("The server would not accept what this machine sent ({code}). The two "
                 "are probably running different versions.").format(code=code)
    return _messages().get(code) or fallback.format(code=code or '?')


def sync_error_message(code):
    """
    What to show wherever synchronisation reports a failure by itself.

    The common case, and the reason this is not one function: the settings
    status line, the header notice and the connection check all pass on
    whatever the last cycle happened to record. Calling that "Sign-in failed"
    told a user who had not touched the sign-in form for months that signing
    in was the problem - "Sign-in failed (busy)." for a server that was merely
    occupied at that moment.
    """
    return _message(code, _("Unexpected error ({code})."))


def sign_in_error_message(code):
    """
    What to show under the sign-in form, where a failure really is about
    signing in - and where naming that is more use than a bare code.
    """
    return _message(code, _("Sign-in failed ({code})."))


def register_error_message(code):
    """
    What to show under the form that redeems an invitation.

    Its own headline, and one explanation of its own: an answer that never
    arrived. After a sign-in that only means trying again. After this it is
    the one moment nobody can tell whether the account exists - the server
    finishes its work either way - and sync_client.register() has already
    tried signing in to find out. So what is left to say is both halves.
    """
    if code in UNANSWERED:
        return _("No usable answer came back from the server. If it created the account "
                 "anyway, signing in above works with the username and password you "
                 "chose; if it did not, the invitation code is still valid and can be "
                 "used again.")
    return _message(code, _("Could not create the account ({code})."))
