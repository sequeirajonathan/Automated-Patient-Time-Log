"""Named sequences, and the things they are not allowed to be.

Most of these hold one line: the page asks for a name from a list, and the list
lives in code. A macro that took steps from a browser would be arbitrary remote
scripting with a friendlier label.
"""

from __future__ import annotations

from pathlib import Path

import re

import builtins

import ast

import json
import time
from contextlib import contextmanager
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from conftest import fast_clock

from apt_log import macros
from apt_log.macros import AUTO_AUTH_COOLDOWN


class TestRegistry:
    def test_a_macro_is_asked_for_by_name(self, tmp_path):
        rid = macros.request("hhax_legacy_login", tmp_path / "req.json")
        assert rid
        taken = macros.take_request(tmp_path / "req.json")
        assert taken["name"] == "hhax_legacy_login"

    def test_an_unknown_name_is_refused_at_the_source(self, tmp_path):
        """Not validated on the way out — refused on the way in, so nothing
        unknown is ever written to a file the runner will read."""
        with pytest.raises(KeyError):
            macros.request("rm -rf", tmp_path / "req.json")
        assert not (tmp_path / "req.json").exists()

    def test_a_request_naming_something_unknown_is_dropped(self, tmp_path):
        """Belt and braces: the file is on disk between two processes."""
        path = tmp_path / "req.json"
        path.write_text(json.dumps({"id": "x", "name": "nope", "at": time.time()}),
                        encoding="utf-8")
        assert macros.take_request(path) is None

    def test_every_macro_carries_a_translation_key_not_a_label(self):
        """The UI never receives English from this module."""
        for macro in macros.MACROS.values():
            assert macro.label_key.startswith("macro.")


class TestRequestLifetime:
    def test_a_request_is_claimed_once(self, tmp_path):
        """Two runners, or one restarting, must not both sign in."""
        path = tmp_path / "req.json"
        macros.request("hhax_legacy_login", path)
        assert macros.take_request(path) is not None
        assert macros.take_request(path) is None

    def test_a_stale_request_is_ignored(self, tmp_path):
        """The feed can be down when a button is pressed. A sign-in that fires
        when the process comes back minutes later is a surprise on a phone
        nobody is holding."""
        path = tmp_path / "req.json"
        path.write_text(json.dumps({
            "id": "x", "name": "hhax_legacy_login",
            "at": time.time() - macros.REQUEST_MAX_AGE - 10,
        }), encoding="utf-8")
        assert macros.take_request(path) is None

    def test_no_request_is_not_an_error(self, tmp_path):
        assert macros.take_request(tmp_path / "absent.json") is None


class TestExecution:
    def _runner(self, tmp_path):
        return macros.Runner(tmp_path / "req.json", tmp_path / "status.json")

    def test_progress_is_published_as_it_goes(self, tmp_path):
        seen = []

        def fake(_driver, report):
            report("macro.step.launching")
            seen.append(macros.read_status(tmp_path / "status.json").step)
            report("macro.step.signing_in")
            seen.append(macros.read_status(tmp_path / "status.json").step)

        with patch.dict(macros.MACROS,
                        {"t": macros.Macro("t", "macro.t", fake)}), \
             patch.object(macros, "read_status", macros.read_status), \
             patch("apt_log.resident.run", lambda work: work(MagicMock())), \
             patch("apt_log.ui.mirror.publish"):
            self._runner(tmp_path).execute("t", "r1")

        assert seen == ["macro.step.launching", "macro.step.signing_in"]

    def test_a_finished_macro_says_so(self, tmp_path):
        with patch.dict(macros.MACROS,
                        {"t": macros.Macro("t", "macro.t", lambda d, r: None)}), \
             patch("apt_log.resident.run", lambda work: work(MagicMock())), \
             patch("apt_log.ui.mirror.publish"):
            status = self._runner(tmp_path).execute("t", "r1")
        assert status.state == "done"
        assert macros.read_status(tmp_path / "status.json").state == "done"

    def test_a_failure_is_reported_without_leaking_its_message(self, tmp_path):
        """The status is shown to her. Macro failures are structural, so the
        exception type is the useful part and the message is where a credential
        or a patient name would ride along."""
        def boom(_driver, _report):
            raise RuntimeError("password Hunter2 rejected for PACIENTE FICTICIA")

        with patch.dict(macros.MACROS,
                        {"t": macros.Macro("t", "macro.t", boom)}), \
             patch("apt_log.resident.run", lambda work: work(MagicMock())), \
             patch("apt_log.ui.mirror.publish"):
            status = self._runner(tmp_path).execute("t", "r1")

        assert status.state == "failed"
        assert status.error == "RuntimeError"
        blob = json.dumps(status.__dict__)
        for secret in ("Hunter2", "PACIENTE", "FICTICIA"):
            assert secret not in blob

    def test_no_session_is_a_failure_not_a_crash(self, tmp_path):
        with patch.dict(macros.MACROS,
                        {"t": macros.Macro("t", "macro.t", lambda d, r: None)}), \
             patch("apt_log.resident.run",
                   side_effect=RuntimeError("no Appium session available")), \
             patch("apt_log.ui.mirror.publish"):
            status = self._runner(tmp_path).execute("t", "r1")
        assert status.state == "failed"


class TestTheLineMacrosDoNotCross:
    def test_only_the_entry_macro_clocks_in(self):
        """Signing in is twelve taps with no judgement in them. Clocking in is
        one tap that produces a record and, if wrong, a call from the agency.
        The line is about which mistakes are recoverable, not which are hard.

        THE LINE MOVED, ON PURPOSE, AND THIS IS WHERE IT SITS NOW. It used to
        be "no macro clocks in", enforced by grepping the module for the
        tokens a clock-in control is named by. Arm-and-fire crossed that line
        deliberately: `evv_entry` exists to write a record, under an
        attestation somebody made per block. The grep only kept passing
        afterwards because the two apps walked first happen to caption their
        controls "Check in" and "Comenzar Visita" rather than "clock in" —
        an accident of vocabulary, not a guard. HHAeXchange+'s is
        `schedule_screen_clock_in`, and it would have failed the old test for
        no reason that mattered.

        So the rule is stated as what it always meant: exactly one macro may
        press a check-in, and pressing it by hand asks first.
        """
        import inspect
        from apt_log import macros as mod

        may = {"evv_entry"}
        tokens = ("clock_in", "EVV_ENTRY_WORDS", "_uma_entry")
        for name, macro in mod.MACROS.items():
            if name in may:
                continue
            source = inspect.getsource(macro.run)
            for token in tokens:
                assert token not in source, (name, token)

        # And a press from the portal is never a stray tap: it asks, because
        # from that page it looks like every other button and is not one.
        assert "evv_entry" in mod.CONFIRM

    def test_a_macro_refuses_an_unrecognised_dialog(self):
        """Same rule the session module holds. A macro is not an excuse to tap
        through something nothing has read."""
        from apt_log.screens import session as session_mod

        driver = MagicMock()
        with patch.object(session_mod, "modal_message", return_value="¿Borrar todo?"), \
             patch.object(session_mod, "is_expired", return_value=False):
            with pytest.raises(RuntimeError, match="unrecognised"):
                macros._hhax_legacy_login(driver, lambda _s: None)


class TestWaiting:
    """The macro is faster than a person reading output, which is the bug.

    The first live run submitted credentials, asked whether the agency screen was
    showing before the app had drawn it, skipped the selection, and failed the
    home check — with the phone sitting on the agency screen the whole time. The
    manual walkthrough that "proved" the steps had prints between them, and that
    delay was enough to hide it.
    """

    def test_it_waits_rather_than_asking_once(self):
        answers = [False, False, True]
        assert macros.wait_for(lambda: answers.pop(0), timeout=5, poll=0.01) is True

    def test_it_gives_up_rather_than_hanging(self):
        assert macros.wait_for(lambda: False, timeout=0.05, poll=0.01) is False

    def test_a_screen_mid_transition_reads_as_not_yet(self):
        """Reading a hierarchy while it is being rebuilt raises. That is "not
        ready", not "broken", and treating it as an error would abandon a macro
        that was about to succeed."""
        state = {"n": 0}

        def flaky():
            state["n"] += 1
            if state["n"] < 3:
                raise RuntimeError("stale element")
            return True

        assert macros.wait_for(flaky, timeout=5, poll=0.01) is True

    def test_the_landing_screen_is_not_the_macros_business(self):
        """It used to wait for agency-or-home and then choose the agency. The
        owner's correction: the button handles auth and nothing else — where
        the app lands after sign-in, and which agency to enter, are hers."""
        import inspect
        source = inspect.getsource(macros._hhax_legacy_login)
        assert "AgencyScreen" not in source
        assert "AGENCY_NAME" not in source


class TestAutofillDialog:
    """Android's own "Save password?" prompt.

    It appears over the app the instant credentials are submitted. Because it
    belongs to the system rather than the app, nothing in screens/session.py was
    looking for it — so the sign-in macro reached the agency step and then waited
    twenty seconds at a screen that was never going to change.
    """

    def test_it_is_declined_when_present(self):
        driver = MagicMock()
        button = MagicMock()
        driver.find_elements.return_value = [button]
        assert macros.dismiss_autofill(driver) is True
        button.click.assert_called_once()

    def test_nothing_happens_when_it_is_absent(self):
        driver = MagicMock()
        driver.find_elements.return_value = []
        assert macros.dismiss_autofill(driver) is False

    def test_it_declines_rather_than_accepts(self):
        """Storing the agency password in the phone's autofill is a credential
        decision, and taking it silently in the affirmative on someone else's
        work phone is not this code's call."""
        assert macros.AUTOFILL_DECLINE.endswith("autofill_save_no")
        import inspect
        assert "autofill_save_yes" not in inspect.getsource(macros)


class TestOpenMacros:
    """One per app, and they only bring the app to the front.

    For an app she is already signed into, Android's own state keeping makes
    this the whole of switching to it. For the three apps whose sign-in flows
    have never been walked, it is also the most a button may honestly do:
    opening a screen nobody has mapped is safe exactly because it does nothing
    on it.
    """

    def test_all_four_apps_have_one(self):
        from apt_log.macros import MACROS
        for name in ("open_hhax_legacy", "open_hhax_uma",
                     "open_mobile_caregiver", "open_inmyteam"):
            assert name in MACROS

    def test_it_activates_and_verifies_the_foreground_package(self):
        from unittest.mock import MagicMock

        from apt_log.macros import MACROS

        driver = MagicMock()
        driver.current_activity = ".Something"
        driver.current_package = "com.hhaexchange.uma"
        MACROS["open_hhax_uma"].run(driver, lambda _k: None)
        driver.activate_app.assert_called_once_with("com.hhaexchange.uma")

    def test_it_fails_rather_than_pretending(self):
        """The wrong app in front must be a failure she can see, not a quiet
        wireframe of something she did not ask for."""
        from unittest.mock import MagicMock, patch as patch_mod

        import pytest as pytest_mod

        from apt_log import macros as macros_mod
        from apt_log.macros import MACROS

        driver = MagicMock()
        driver.current_activity = ".Something"
        driver.current_package = "com.wrong.app"
        with patch_mod.object(macros_mod.time, "sleep"), \
             patch_mod.object(macros_mod.time, "monotonic",
                              side_effect=[i * 0.5 for i in range(200)]):
            with pytest_mod.raises(RuntimeError):
                MACROS["open_hhax_uma"].run(driver, lambda _k: None)


class TestAuthOnlyMacro:
    """The button handles auth and nothing else.

    The owner's correction, verbatim: sign in only when auth inputs are on
    screen, never pick the agency — which agency to enter is her tap. And a
    signed-in app pressed again must cost nothing but the app coming forward.
    """

    def _run(self, driver, steps, auth_result, still_login_after=False):
        from unittest.mock import patch as patch_mod

        from apt_log.macros import MACROS

        with patch_mod("apt_log.screens.session.modal_message",
                       return_value=""), \
             patch_mod("apt_log.screens.login.authenticate_if_needed",
                       return_value=auth_result) as auth, \
             patch_mod("apt_log.screens.login.LoginScreen") as login_cls, \
             patch_mod("apt_log.macros.dismiss_autofill", return_value=True), \
             patch_mod("apt_log.macros.time.sleep"), fast_clock():
            login_cls.return_value.is_displayed.return_value = still_login_after
            MACROS["hhax_legacy_login"].run(driver, steps.append)
        return auth

    def test_a_signed_in_app_costs_nothing_but_coming_forward(self):
        from unittest.mock import MagicMock

        driver = MagicMock()
        steps = []
        self._run(driver, steps, auth_result=False)
        assert steps == ["macro.step.launching", "macro.step.clearing",
                         "macro.step.signing_in"]

    def test_auth_runs_when_the_password_field_is_there(self):
        from unittest.mock import MagicMock

        driver = MagicMock()
        steps = []
        auth = self._run(driver, steps, auth_result=True)
        auth.assert_called_once()
        assert steps[-1] == "macro.step.checking"

    def test_the_agency_is_never_chosen_for_her(self):
        """Which agency to enter is a decision, and decisions are her taps.
        The macro's steps must not contain the agency step at all."""
        from unittest.mock import MagicMock

        driver = MagicMock()
        steps = []
        self._run(driver, steps, auth_result=True)
        assert "macro.step.agency" not in steps

    def test_credentials_that_do_not_take_are_a_failure_not_a_shrug(self):
        import itertools
        from unittest.mock import MagicMock, patch as patch_mod

        import pytest as pytest_mod

        from apt_log.macros import MACROS

        driver = MagicMock()
        with patch_mod("apt_log.screens.session.modal_message",
                       return_value=""), \
             patch_mod("apt_log.screens.login.authenticate_if_needed",
                       return_value=True), \
             patch_mod("apt_log.screens.login.LoginScreen") as login_cls, \
             patch_mod("apt_log.macros.dismiss_autofill", return_value=True), \
             patch_mod("apt_log.macros.time.sleep"), \
             patch_mod("apt_log.macros.time.monotonic",
                       side_effect=itertools.count(step=0.5)):
            login_cls.return_value.is_displayed.return_value = True
            with pytest_mod.raises(RuntimeError, match="still on the sign-in"):
                MACROS["hhax_legacy_login"].run(driver, lambda _k: None)

    def test_home_under_a_modal_is_not_signed_in(self):
        """The expiry alert lands on top of HomeActivity; an unrecognised
        dialog is a stop, not something the macro may click through."""
        from unittest.mock import MagicMock, patch as patch_mod

        import pytest as pytest_mod

        from apt_log.macros import MACROS

        driver = MagicMock()
        with patch_mod("apt_log.screens.session.modal_message",
                       return_value="¿Seguro que desea salir?"), \
             patch_mod("apt_log.screens.session.is_expired",
                       return_value=False), \
             patch_mod("apt_log.macros.time.sleep"):
            with pytest_mod.raises(RuntimeError, match="unrecognised"):
                MACROS["hhax_legacy_login"].run(driver, lambda _k: None)


class TestAutoAuth:
    """Landing on the sign-in screen IS the request to sign in.

    The app expires its session mid-use; the alert's only button lands on a
    screen the portal will not photograph and nobody may type into. The
    runner signs in without being asked — for the one app whose sequence is
    proven, only on a fresh sighting, and behind a cooldown that keeps a
    bad-credential day from becoming a loop.
    """

    def _doc(self, tmp_path, app="com.hhaexchange.uma", screen="login",
             age=0.0, blocked=""):
        import datetime as dt

        path = tmp_path / "screen.json"
        at = (dt.datetime.now() - dt.timedelta(seconds=age)).isoformat()
        path.write_text(json.dumps({"app": app, "screen": screen,
                                    "blocked": blocked, "at": at}))
        return path

    def _watching(self, tmp_path, n=1):
        path = tmp_path / "viewers.json"
        path.write_text(json.dumps({"n": n}))
        return path

    def _secrets(self):
        from apt_log.secrets import (UMA_PASSWORD, UMA_USERNAME,
                                     MemorySecretProvider)

        return MemorySecretProvider(**{UMA_USERNAME: "u", UMA_PASSWORD: "p"})

    def _runner(self, tmp_path):
        return macros.Runner(tmp_path / "req.json", tmp_path / "status.json",
                             screen_path=tmp_path / "screen.json",
                             viewers_path=self._watching(tmp_path),
                             secrets=self._secrets())

    def test_a_fresh_login_screen_triggers_sign_in(self, tmp_path):
        self._doc(tmp_path)
        runner = self._runner(tmp_path)
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is True
        assert execute.call_args.args[0] == "hhax_uma_login"

    def test_the_cooldown_prevents_a_retry_storm(self, tmp_path):
        self._doc(tmp_path)
        runner = self._runner(tmp_path)
        with patch.object(runner, "execute"):
            assert runner.maybe_auto_auth() is True
            assert runner.maybe_auto_auth() is False

    def test_one_apps_sign_in_does_not_silence_another(self, tmp_path):
        """Seen on the live phone: Mobile Caregiver+ signed itself in, and
        inMyTeam then sat on its splash with somebody watching and nothing
        happened — because the per-macro cooldown fell back to the shared
        timestamp the other app had just set. Different apps, different
        credentials, different clocks."""
        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     INMYTEAM_PHONE, MC_PIN,
                                     MemorySecretProvider)

        runner = macros.Runner(
            tmp_path / "req.json", tmp_path / "status.json",
            screen_path=tmp_path / "screen.json",
            viewers_path=self._watching(tmp_path),
            secrets=MemorySecretProvider(**{APP_USERNAME: "u",
                                            APP_PASSWORD: "p",
                                            MC_PIN: "2580",
                                            INMYTEAM_PHONE: "3055550123"}))
        ran = []
        with patch.object(runner, "execute", side_effect=lambda n, r: ran.append(n)):
            self._doc(tmp_path, app="com.tellus.evv.v2")
            assert runner.maybe_auto_auth() is True
            # Now the other app's sign-in screen, immediately after.
            path = tmp_path / "screen.json"
            import datetime as dt

            path.write_text(json.dumps({
                "app": "com.inmyteam.inmyteam", "screen": "unknown",
                "blocked": "", "at": dt.datetime.now().isoformat(),
                "statics": [{"txt": "Let’s Get Started"}], "elements": []}))
            assert runner.maybe_auto_auth() is True
        assert ran == ["mobile_caregiver_pin", "inmyteam_login"]

    def test_a_macro_that_texts_somebody_waits_much_longer(self, tmp_path):
        """Its own cooldown, because its retry costs a message on a real
        person's phone rather than a wasted second."""
        import datetime as dt

        from apt_log.secrets import INMYTEAM_PHONE, MemorySecretProvider

        runner = macros.Runner(
            tmp_path / "req.json", tmp_path / "status.json",
            screen_path=tmp_path / "screen.json",
            viewers_path=self._watching(tmp_path),
            secrets=MemorySecretProvider(**{INMYTEAM_PHONE: "3055550123"}))

        def splash():
            (tmp_path / "screen.json").write_text(json.dumps({
                "app": "com.inmyteam.inmyteam", "screen": "unknown",
                "blocked": "", "at": dt.datetime.now().isoformat(),
                "statics": [{"txt": "Let’s Get Started"}], "elements": []}))

        with patch.object(runner, "execute"):
            splash()
            assert runner.maybe_auto_auth() is True
            # Past the ordinary cooldown, nowhere near this one.
            runner._auto_auth_seen["inmyteam_login"] -= AUTO_AUTH_COOLDOWN + 5
            splash()
            assert runner.maybe_auto_auth() is False
            runner._auto_auth_seen["inmyteam_login"] -= macros.SMS_AUTH_COOLDOWN
            splash()
            assert runner.maybe_auto_auth() is True

    def test_a_stale_sighting_is_not_a_landing(self, tmp_path):
        """Screens flash through login during startup, and an old document
        may describe a screen long gone."""
        self._doc(tmp_path, age=macros.AUTO_AUTH_FRESH + 5)
        runner = self._runner(tmp_path)
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()

    @pytest.mark.parametrize("app,screen", [
        ("com.inmyteam.inmyteam", "login"),     # no auth flow mapped
        ("com.hhaexchange.caregiver", "home"),  # not a login screen
    ])
    def test_only_the_proven_apps_login_screen(self, tmp_path, app, screen):
        self._doc(tmp_path, app=app, screen=screen)
        runner = self._runner(tmp_path)
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()

    def test_the_uma_login_screen_fires_its_own_macro(self, tmp_path):
        """The legacy credentials serve both HHAeXchange apps, so landing on
        HHAeXchange+'s auth screen signs in with nothing extra configured."""
        self._doc(tmp_path, app="com.hhaexchange.uma", screen="login")
        runner = self._runner(tmp_path)
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is True
        assert execute.call_args.args[0] == "hhax_uma_login"

    def test_nobody_watching_means_nothing_fires(self, tmp_path):
        """Unwatched, the app's inactivity timer signs the session back out
        and the two loop all night. Signing in is a service to a viewer, not
        a state the phone owes the void."""
        self._doc(tmp_path)
        runner = macros.Runner(tmp_path / "req.json", tmp_path / "status.json",
                               screen_path=tmp_path / "screen.json",
                               viewers_path=self._watching(tmp_path, n=0),
                               secrets=self._secrets())
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()

    def test_a_dead_uis_stale_claim_counts_as_nobody(self, tmp_path):
        """The file says someone is watching, but its mtime is old — the UI
        that wrote it is gone. A crashed process must not hold the gate open."""
        import os

        self._doc(tmp_path)
        viewers = self._watching(tmp_path, n=2)
        old = __import__("time").time() - macros.VIEWERS_FRESH - 10
        os.utime(viewers, (old, old))
        runner = macros.Runner(tmp_path / "req.json", tmp_path / "status.json",
                               screen_path=tmp_path / "screen.json",
                               viewers_path=viewers, secrets=self._secrets())
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()

    def test_auth_inputs_are_the_signal_not_the_activity_name(self, tmp_path):
        """The flight recorder's fourth-ever entry: this app hosts its login
        form under an activity classified "startup". The capture refusal says
        credentials are on screen; that is the owner's rule taken literally."""
        self._doc(tmp_path, screen="startup", blocked="password_field")
        runner = self._runner(tmp_path)
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is True
        execute.assert_called_once()


class TestLaunchSteadiness:
    """What the owner reported as flicker, held at the source."""

    def test_the_display_is_woken_before_the_app_is_driven(self):
        """Appium happily drives an app with the display off — the sketch
        showed a homepage while the physical phone was black."""
        import inspect

        for name in ("hhax_legacy_login", "open_hhax_uma"):
            source = inspect.getsource(macros.MACROS[name].run)
            assert "wake_display()" in source

    def test_auto_auth_never_stacks_onto_a_running_macro(self, tmp_path):
        import datetime as dt

        (tmp_path / "screen.json").write_text(json.dumps({
            "app": "com.hhaexchange.caregiver", "screen": "login",
            "blocked": "", "at": dt.datetime.now().isoformat()}))
        (tmp_path / "viewers.json").write_text(json.dumps({"n": 1}))
        macros.write_status(macros.Status(state="running"),
                            tmp_path / "status.json")
        runner = macros.Runner(tmp_path / "req.json", tmp_path / "status.json",
                               screen_path=tmp_path / "screen.json",
                               viewers_path=tmp_path / "viewers.json",
                               secrets=TestAutoAuth()._secrets())
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()

    def test_nor_onto_one_that_just_finished(self, tmp_path):
        """The tile's own walk leaves the login screen visible in the lagging
        screen document for a beat after it finishes — a second auth on top
        was the "why is it signing in twice"."""
        import datetime as dt

        (tmp_path / "screen.json").write_text(json.dumps({
            "app": "com.hhaexchange.caregiver", "screen": "login",
            "blocked": "", "at": dt.datetime.now().isoformat()}))
        (tmp_path / "viewers.json").write_text(json.dumps({"n": 1}))
        macros.write_status(macros.Status(state="done"),
                            tmp_path / "status.json")
        runner = macros.Runner(tmp_path / "req.json", tmp_path / "status.json",
                               screen_path=tmp_path / "screen.json",
                               viewers_path=tmp_path / "viewers.json",
                               secrets=TestAutoAuth()._secrets())
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()


class TestADeadSessionRevivesItselfWhenAVisitNeedsIt:
    """Nobody watching is not the same fact as nothing needing the app.

    The session expires on the app's own inactivity timer. Overnight nobody
    is on the portal, so the watcher gate refused to run the one thing that
    fixes it: the phone stood on the sign-in page until morning and the
    visit fired into a signed-out app.

    The second door is an ARMED visit relying on that app — already a
    person's attestation that the caregiver is with the patient — and it is
    the only thing that opens the unattended path.
    """

    def _doc(self, tmp_path, app="com.hhaexchange.uma"):
        import datetime as dt

        (tmp_path / "screen.json").write_text(json.dumps(
            {"app": app, "screen": "login", "blocked": "",
             "at": dt.datetime.now().isoformat()}))

    def _unwatched(self, tmp_path):
        """Nobody on a socket, and nobody recently either — the overnight
        state. An empty stamp is what `someone_is_watching` reads as no."""
        (tmp_path / "viewers.json").write_text(json.dumps({"n": 0,
                                                           "seen": 0}))

    def _runner(self, tmp_path):
        return macros.Runner(tmp_path / "req.json", tmp_path / "status.json",
                             screen_path=tmp_path / "screen.json",
                             viewers_path=tmp_path / "viewers.json",
                             secrets=TestAutoAuth()._secrets())

    def test_unwatched_and_nothing_due_still_refuses(self, tmp_path):
        """The case the gate was built for, and it must not regress: an
        unwatched phone must not loop sign-in against its own timer."""
        self._doc(tmp_path)
        self._unwatched(tmp_path)
        runner = self._runner(tmp_path)
        with patch.object(runner, "_needs_reviving", return_value=False), \
             patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()

    def test_unwatched_but_a_visit_needs_it_signs_in(self, tmp_path):
        self._doc(tmp_path)
        self._unwatched(tmp_path)
        runner = self._runner(tmp_path)
        with patch.object(runner, "_needs_reviving", return_value=True), \
             patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is True
        assert execute.call_args.args[0] == "hhax_uma_login"

    def test_the_question_is_asked_about_the_app_in_front(self, tmp_path):
        """A visit in one app is no reason to sign into another, so the app
        has to reach `_needs_reviving` — not just the fact of a visit."""
        self._doc(tmp_path, app="com.hhaexchange.uma")
        self._unwatched(tmp_path)
        runner = self._runner(tmp_path)
        with patch.object(runner, "_needs_reviving",
                          return_value=True) as needs, \
             patch.object(runner, "execute"):
            runner.maybe_auto_auth()
        assert needs.call_args.args[0] == "com.hhaexchange.uma"

    def test_a_watcher_alone_is_still_enough(self, tmp_path):
        """The original door stays open, and it must not start depending on
        a schedule: she opens the portal, sees the sign-in page, and it
        signs in — armed visit or not."""
        self._doc(tmp_path)
        (tmp_path / "viewers.json").write_text(json.dumps({"n": 1}))
        runner = self._runner(tmp_path)
        with patch.object(runner, "_needs_reviving",
                          return_value=False) as needs, \
             patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is True
        execute.assert_called_once()
        needs.assert_not_called()

    def test_a_stop_still_means_stop_on_the_unattended_path(self, tmp_path):
        """The latch is what stands between a bad credential and a locked
        account. The new door must not walk around it."""
        self._doc(tmp_path)
        self._unwatched(tmp_path)
        runner = self._runner(tmp_path)
        runner.stop_auth("hhax_uma_login", "too_many_failures")
        with patch.object(runner, "_needs_reviving", return_value=True), \
             patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()

    def test_a_screen_that_is_not_a_login_is_left_alone(self, tmp_path):
        """Being needed is permission to sign IN, not permission to act on
        whatever happens to be in front."""
        import datetime as dt

        (tmp_path / "screen.json").write_text(json.dumps(
            {"app": "com.hhaexchange.uma", "screen": "home", "blocked": "",
             "at": dt.datetime.now().isoformat()}))
        self._unwatched(tmp_path)
        runner = self._runner(tmp_path)
        with patch.object(runner, "_needs_reviving", return_value=True), \
             patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()

    def test_no_schedule_at_all_is_not_a_reason_to_sign_in(self, tmp_path):
        """`_needs_reviving` answers NO to everything it cannot establish,
        which leaves the watcher-only behaviour exactly as it was."""
        runner = self._runner(tmp_path)
        with patch("apt_log.arming.armed",
                   side_effect=OSError("no state dir")):
            assert runner._needs_reviving("com.hhaexchange.uma") is False

    def test_nothing_armed_is_answered_without_reading_a_schedule(self,
                                                                  tmp_path):
        """The shipped state, and the cheap question: with no switch thrown
        there is nothing to read a schedule for."""
        runner = self._runner(tmp_path)
        with patch("apt_log.arming.armed", return_value=set()), \
             patch("apt_log.schedule.load") as load:
            assert runner._needs_reviving("com.hhaexchange.uma") is False
        load.assert_not_called()

    def test_an_empty_app_is_never_needed(self, tmp_path):
        runner = self._runner(tmp_path)
        assert runner._needs_reviving("") is False


class TestAuthMacroFor:
    """An app gets automatic sign-in only once its secrets are on the device.

    An auth macro without its credentials fails on every auto-auth attempt,
    ninety seconds apart, for as long as someone watches. Gating on secret
    presence keeps an uncredentialed app's tile honest — the macro is still
    offered for a manual press, but the background loop never starts.
    """

    def _full_provider(self):
        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME, MC_PIN,
                                     UMA_PASSWORD, UMA_USERNAME,
                                     MemorySecretProvider)

        return MemorySecretProvider(**{
            APP_USERNAME: "u", APP_PASSWORD: "p",
            UMA_USERNAME: "e", UMA_PASSWORD: "w", MC_PIN: "1234"})

    def test_each_credentialed_app_maps_to_its_own_macro(self):
        provider = self._full_provider()
        assert (macros.auth_macro_for("com.hhaexchange.uma", provider)
                == "hhax_uma_login")
        assert (macros.auth_macro_for("com.tellus.evv.v2", provider)
                == "mobile_caregiver_pin")

    def test_a_retired_app_never_signs_itself_in(self):
        """Its one patient moved to HHAeXchange+, so a session on it is a
        session nobody is going to use — and signing one in unprompted is
        exactly the churn the watcher's gate exists to avoid. Credentials
        for it are still on the device; that is not what decides this."""
        assert macros.auth_macro_for("com.hhaexchange.caregiver",
                                     self._full_provider()) is None

    def test_but_its_macro_is_still_there_to_be_asked_for(self):
        """Retired, not demolished: fetching an old record deliberately is
        the case retirement should still allow."""
        assert "hhax_legacy_login" in macros.MACROS

    def test_a_missing_secret_withholds_the_macro(self):
        """Only HHAeXchange+'s credentials exist: the PIN app stays manual."""
        from apt_log.secrets import (UMA_PASSWORD, UMA_USERNAME,
                                     MemorySecretProvider)

        provider = MemorySecretProvider(**{UMA_USERNAME: "u",
                                           UMA_PASSWORD: "p"})
        assert (macros.auth_macro_for("com.hhaexchange.uma", provider)
                == "hhax_uma_login")
        assert macros.auth_macro_for("com.tellus.evv.v2", provider) is None

    def test_the_legacy_credentials_serve_both_hhaexchange_apps(self):
        """One account fronts both apps — the owner's word. The legacy
        credentials already on the device credential HHAeXchange+ too, so
        it auto-signs-in with nothing more configured."""
        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)

        provider = MemorySecretProvider(**{APP_USERNAME: "u",
                                           APP_PASSWORD: "p"})
        assert (macros.auth_macro_for("com.hhaexchange.uma", provider)
                == "hhax_uma_login")

    def test_half_a_credential_pair_is_not_enough(self):
        from apt_log.secrets import UMA_USERNAME, MemorySecretProvider

        provider = MemorySecretProvider(**{UMA_USERNAME: "e"})
        assert macros.auth_macro_for("com.hhaexchange.uma", provider) is None

    def test_an_app_without_an_auth_flow_gets_none(self):
        """inMyTeam keeps its session alive on its own; nothing is mapped."""
        provider = self._full_provider()
        assert macros.auth_macro_for("com.inmyteam.inmyteam", provider) is None
        assert macros.auth_macro_for("", provider) is None


class TestUmaLogin:
    """HHAeXchange+ signs in through a web form — and only when asked to."""

    def _driver(self, activity):
        driver = MagicMock()
        driver.current_activity = activity
        driver.current_package = "com.hhaexchange.uma"
        return driver

    def test_an_alive_session_is_left_alone(self):
        """A substantive screen with no auth ask on it means signed in:
        nothing is ever tapped. (The credentials are read up front — before
        any tap, which is the doctrine — but reading a file is not an
        action on the phone.)"""
        import itertools

        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)

        driver = self._driver("com.hhaexchange.uma.MainActivity")
        driver.find_elements.return_value = []      # no expiry dialog either
        driver.page_source = '<a clickable="true"/>' * 5   # a real screen
        provider = MemorySecretProvider(**{APP_USERNAME: "u",
                                           APP_PASSWORD: "p"})
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=provider), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["hhax_uma_login"].run(driver, lambda _k: None)
        assert not any(
            c for c in driver.method_calls if c[0].endswith(".click"))

    def test_the_expiry_dialog_is_restarted_over_adb_not_clicked(self):
        """'Desconectado — se ha cerrado la sesión': a FRESH STACK is the
        recovery. Clicking the dialog's exit walks into the stale activity
        stack, which swallows the sign-in redirect (watched live twice:
        Chrome submits, the dialog resurfaces). And the restart must not go
        through the driver — terminate_app against exactly this wedged app
        hung inside its HTTP call for an hour and froze the whole runner.
        Plain adb force-stops and relaunches; a cold start lands directly
        on the pending Chrome form, which the ordinary walk fills."""
        import itertools

        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)

        driver = self._driver("com.hhaexchange.uma.HomeActivity")
        state = {"dismissed": False}
        exit_btn = MagicMock()
        adb_calls = []

        def adb(cmd, **_kw):
            adb_calls.append(cmd)
            if cmd[2:4] == ["am", "force-stop"]:
                state["dismissed"] = True
            return MagicMock(returncode=0)

        def find_elements(_by, selector):
            if "Regresar al inicio" in selector:
                return [] if state["dismissed"] else [exit_btn]
            if 'resource-id=' in selector and state["dismissed"]:
                return [MagicMock()]
            if "Iniciar sesi" in selector and state["dismissed"]:
                return [MagicMock()]
            return []
        driver.find_elements.side_effect = find_elements

        provider = MemorySecretProvider(**{APP_USERNAME: "u",
                                           APP_PASSWORD: "p"})
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=provider), \
             patch("apt_log.macros.subprocess.run", side_effect=adb), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            try:
                macros.MACROS["hhax_uma_login"].run(driver, lambda _k: None)
            except RuntimeError:
                pass    # the mock form is shallow past the fields
        assert any(c[2:4] == ["am", "force-stop"] for c in adb_calls)
        assert any(c[2] == "monkey" for c in adb_calls)
        exit_btn.click.assert_not_called()
        driver.terminate_app.assert_not_called()

    def test_a_dialog_surviving_the_restart_is_clicked_as_a_last_resort(self):
        """A fresh stack has nothing stale to strand the redirect in, so if
        the dialog somehow comes back after the restart, its button is the
        one exit left — pressed once, never looped on."""
        import itertools

        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)

        driver = self._driver("com.hhaexchange.uma.HomeActivity")
        state = {"restarted": False, "dismissed": False}
        exit_btn = MagicMock()
        exit_btn.click.side_effect = \
            lambda: state.__setitem__("dismissed", True)

        def adb(cmd, **_kw):
            if cmd[2:4] == ["am", "force-stop"]:
                state["restarted"] = True
            return MagicMock(returncode=0)

        def find_elements(_by, selector):
            if "Regresar al inicio" in selector:
                return [] if state["dismissed"] else [exit_btn]
            if 'resource-id=' in selector and state["dismissed"]:
                return [MagicMock()]
            return []
        driver.find_elements.side_effect = find_elements

        provider = MemorySecretProvider(**{APP_USERNAME: "u",
                                           APP_PASSWORD: "p"})
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=provider), \
             patch("apt_log.macros.subprocess.run", side_effect=adb), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            try:
                macros.MACROS["hhax_uma_login"].run(driver, lambda _k: None)
            except RuntimeError:
                pass    # the mock form is shallow past the fields
        assert state["restarted"] is True
        exit_btn.click.assert_called_once()

    def test_missing_credentials_stop_the_macro_before_any_tap(self):
        """The secrets are read before the first tap, so an uncredentialed
        run fails cleanly on a screen it has not touched."""
        import itertools

        from apt_log.secrets import MemorySecretProvider, SecretNotFound

        driver = self._driver("com.hhaexchange.uma.AuthActivity")
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=MemorySecretProvider()), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            with pytest.raises(SecretNotFound):
                macros.MACROS["hhax_uma_login"].run(driver, lambda _k: None)
        driver.find_elements.assert_not_called()

    def test_the_legacy_credentials_are_the_fallback(self):
        """One account fronts both HHAeXchange apps: with only the legacy
        credentials on the device, the walk still begins — it does not stop
        at a missing-secret error."""
        import itertools

        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)

        driver = self._driver("com.hhaexchange.uma.AuthActivity")
        provider = MemorySecretProvider(**{APP_USERNAME: "u",
                                           APP_PASSWORD: "p"})
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=provider), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            try:
                macros.MACROS["hhax_uma_login"].run(driver, lambda _k: None)
            except RuntimeError:
                pass    # the mock driver's form is shallow; that is fine —
                        # what matters is the secrets were satisfied
        driver.find_elements.assert_called()


class TestMobileCaregiverPin:
    """Mobile Caregiver+ unlocks by tapping its own keypad.

    Ten Buttons whose whole text is one digit, a backspace ImageButton beside
    the zero, and "Log in as a new user" under them. The bounds below are the
    ones the flight recorder caught on the real phone.
    """

    # Three across, laid out the way the recording shows.
    KEY_W, KEY_H = 34, 34

    def _keypad(self, digits="1234567890", backspace=True):
        rows = []
        for i, d in enumerate(digits):
            x = 299 + (i % 3) * 44
            y = 784 + (i // 3) * 44
            rows.append(f'<node class="android.widget.Button" resource-id="" '
                        f'clickable="true" text="{d}" content-desc="" '
                        f'bounds="[{x},{y}][{x + self.KEY_W},{y + self.KEY_H}]"'
                        f' package="com.tellus.evv.v2"/>')
        if backspace:
            rows.append('<node class="android.widget.ImageButton" '
                        'resource-id="" clickable="true" text="" '
                        'content-desc="Suprimir" bounds="[387,916][421,950]" '
                        'package="com.tellus.evv.v2"/>')
        rows.append('<node class="android.widget.Button" clickable="true" '
                    'resource-id="com.tellus.evv:id/buttonLoginAsNewUser" '
                    'text="Log in as a new user" content-desc="" '
                    'bounds="[296,955][423,985]" package="com.tellus.evv.v2"/>')
        return "<hierarchy>" + "".join(rows) + "</hierarchy>"

    def _run(self, driver, pin="2580"):
        import itertools

        from apt_log.secrets import MC_PIN, MemorySecretProvider

        taps = []
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.macros._tap_xy",
                   side_effect=lambda x, y: taps.append((x, y))), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=MemorySecretProvider(**{MC_PIN: pin})), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["mobile_caregiver_pin"].run(driver, lambda _k: None)
        return taps

    def _driver(self, sources, advance_after=4):
        """A phone that hands back each hierarchy in turn and unlocks once
        the code is in."""
        from unittest.mock import PropertyMock

        state = {"activity": "com.tellus.evv.v2.PinActivity", "taps": 0}
        driver = MagicMock()
        type(driver).current_activity = PropertyMock(
            side_effect=lambda: state["activity"])
        pages = list(sources)

        def source():
            return pages[0] if len(pages) == 1 else pages.pop(0)

        type(driver).page_source = PropertyMock(side_effect=source)
        return driver, state

    def test_the_code_is_tapped_into_the_keypad(self):
        driver, state = self._driver([self._keypad()])
        # The screen advances by itself once the last digit lands.
        original = macros._mc_tap

        def tap(bounds, _o=original):
            state["taps"] += 1
            _o(bounds)
            if state["taps"] >= 4 + 6:      # six clears, then four digits
                state["activity"] = "com.tellus.evv.v2.HomeActivity"

        with patch.object(macros, "_mc_tap", side_effect=tap):
            taps = self._run(driver)
        # The last four are the code, in order, on the right keys — the
        # centres derived from the same layout the fixture draws, so a
        # mistyped expectation cannot pass by agreeing with itself.
        def centre(d):
            i = "1234567890".index(d)
            x = 299 + (i % 3) * 44
            y = 784 + (i // 3) * 44
            return (x + self.KEY_W // 2, y + self.KEY_H // 2)

        assert taps[-4:] == [centre(d) for d in "2580"]

    def test_whatever_was_half_typed_is_cleared_first(self):
        """Appending to somebody else's two digits makes a WRONG passcode,
        and this app locks after a few of those."""
        driver, state = self._driver([self._keypad()])
        original = macros._mc_tap

        def tap(bounds, _o=original):
            state["taps"] += 1
            _o(bounds)
            if state["taps"] >= 10:
                state["activity"] = "com.tellus.evv.v2.HomeActivity"

        with patch.object(macros, "_mc_tap", side_effect=tap):
            taps = self._run(driver)
        assert taps[:6] == [(404, 933)] * 6      # the backspace, six times

    def test_a_keypad_still_being_drawn_is_waited_for(self):
        """The recorder caught one two buttons into ten. Asking for the "4"
        then answered, and the "7" a moment later did not."""
        driver, state = self._driver([self._keypad("12"),
                                      self._keypad("12345"),
                                      self._keypad()])
        original = macros._mc_tap

        def tap(bounds, _o=original):
            state["taps"] += 1
            _o(bounds)
            if state["taps"] >= 10:
                state["activity"] = "com.tellus.evv.v2.HomeActivity"

        with patch.object(macros, "_mc_tap", side_effect=tap):
            taps = self._run(driver)
        assert len(taps) == 10

    def test_a_keypad_that_never_finishes_says_what_it_saw(self):
        driver, _ = self._driver([self._keypad("12")])
        with pytest.raises(RuntimeError, match="of 10 keys"):
            self._run(driver)

    def test_a_code_that_did_not_take_is_never_retyped(self):
        """A second attempt at a passcode that did not take is a second
        WRONG passcode if the first was wrong, and this app locks."""
        driver, _ = self._driver([self._keypad()])
        with pytest.raises(RuntimeError, match="passcode screen"):
            taps = self._run(driver)

    def test_an_unlocked_app_is_left_alone(self):
        import itertools

        driver = MagicMock()
        driver.current_activity = "com.tellus.evv.v2.HomeActivity"
        driver.page_source = "<hierarchy/>"
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider") as provider_cls, \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["mobile_caregiver_pin"].run(driver, lambda _k: None)
        provider_cls.assert_not_called()


class TestInMyTeamWalksToTheCode:
    """Reported from the field: "it should have entered a phone number
    waiting for the OTP but it's not getting me to that step on app launch".

    It never was. inMyTeam had no sign-in macro, so its tile ran the
    open-only one: the app came to the front, landed on its marketing splash
    — "THE FUTURE of home care agencies", one "Let's Get Started" button —
    and waited for a tap nobody was going to give it.

    The walk stops at the code screen on purpose. A macro cannot invent a
    texted code, and the portal's type bar was built for this moment.
    """

    SPLASH = '<node text="Let’s Get Started"/>'
    NUMBER = '<node text="Enter your cell phone number"/><node text="Sign in"/>'
    # The app's own words, off the live screen.
    CODE = ('<node text="Verify Your Account"/>'
            '<node text="A text with a code was sent to"/>'
            '<node text="Enter your code"/><node text="Verify"/>')

    def _driver(self, state):
        """A phone that advances a screen each time something is clicked."""
        driver = MagicMock()
        driver.current_activity = "com.inmyteam.inmyteam.MainActivity"
        driver.current_package = "com.inmyteam.inmyteam"

        def page():
            return {"splash": self.SPLASH, "number": self.NUMBER,
                    "code": self.CODE}[state["at"]]

        def find_elements(_by, selector):
            if "EditText" in selector:
                return [self._box(state)] if state["at"] in ("number",
                                                             "code") else []
            for word in ("Get Started", "Comenzar", "Empezar"):
                if word in selector and state["at"] == "splash":
                    return [self._tap(state, "number")]
            for word in ("Sign in", "Iniciar"):
                if word in selector and state["at"] == "number":
                    # Document order, exactly as the phone reports it: the
                    # full-screen container first, the button after.
                    return [self._root(state), self._tap(state, "code")]
            return []

        driver.find_elements.side_effect = find_elements
        type(driver).page_source = PropertyMock(side_effect=page)
        return driver

    def _tap(self, state, goes_to, size=(600, 60)):
        control = MagicMock()
        control.is_displayed.return_value = True
        control.rect = {"x": 0, "y": 0, "width": size[0], "height": size[1]}
        control.click.side_effect = lambda: state.update(at=goes_to)
        return control

    def _root(self, state):
        """The screen's own root: clickable, full-screen, and it contains
        every word on the page — including "Sign in with your phone number".
        Pressing it does nothing at all."""
        control = MagicMock()
        control.is_displayed.return_value = True
        control.rect = {"x": 0, "y": 0, "width": 720, "height": 1515}
        control.click.side_effect = lambda: state.setdefault("dead", 0)
        return control

    def _box(self, state):
        box = MagicMock()
        box.is_displayed.return_value = True
        state.setdefault("typed", [])
        box.send_keys.side_effect = state["typed"].append
        state.setdefault("boxes", []).append(box)
        return box

    def _run(self, state):
        import itertools

        from apt_log.secrets import INMYTEAM_PHONE, MemorySecretProvider

        driver = self._driver(state)
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=MemorySecretProvider(
                       **{INMYTEAM_PHONE: "3055550123"})), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["inmyteam_login"].run(driver, lambda _k: None)
        return driver

    def test_it_presses_through_the_splash_and_types_the_number(self):
        state = {"at": "splash"}
        self._run(state)
        assert state["at"] == "code"
        assert state["typed"] == ["3055550123"]

    def test_the_box_is_cleared_before_the_number_goes_in(self):
        """The app remembers the last number, and typing into a prefilled
        box appends to it — the trap the HHAeXchange+ web form sprang once."""
        state = {"at": "number"}
        self._run(state)
        assert state["typed"] == ["3055550123"]

    def test_it_stops_at_the_code_rather_than_reporting_signed_in(self):
        """Success here means "now she types the code", and the macro has to
        actually see the app ask for one."""
        steps = []
        state = {"at": "splash"}
        import itertools

        from apt_log.secrets import INMYTEAM_PHONE, MemorySecretProvider

        driver = self._driver(state)
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=MemorySecretProvider(
                       **{INMYTEAM_PHONE: "3055550123"})), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["inmyteam_login"].run(driver, steps.append)
        assert steps[-1] == "macro.step.awaiting_code"

    def _elsewhere(self, tappables):
        """An app showing something this walk does not recognise."""
        driver = MagicMock()
        driver.current_activity = "com.inmyteam.inmyteam.MainActivity"
        driver.current_package = "com.inmyteam.inmyteam"

        def find_elements(_by, selector):
            if selector == '//*[@clickable="true"]':
                return [MagicMock() for _ in range(tappables)]
            return []

        driver.find_elements.side_effect = find_elements
        type(driver).page_source = PropertyMock(return_value="<node/>")
        return driver

    def _bare_run(self, driver):
        import itertools

        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider") as provider_cls, \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["inmyteam_login"].run(driver, lambda _k: None)
        return provider_cls

    def test_a_signed_in_app_is_left_alone(self):
        provider_cls = self._bare_run(self._elsewhere(tappables=6))
        provider_cls.assert_not_called()

    def test_an_unreadable_tree_is_not_mistaken_for_signed_in(self):
        """Live: the macro read the tree of the app the phone was LEAVING,
        found no field in it, and reported done over an inMyTeam splash that
        had not drawn yet. An empty tree is "not yet", not "nothing to do" —
        the trap the HHAeXchange+ macro wrote down and this one sprang."""
        import itertools

        driver = self._elsewhere(tappables=0)
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider"), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            with pytest.raises(RuntimeError, match="not showing anything"):
                macros.MACROS["inmyteam_login"].run(driver, lambda _k: None)

    def test_it_waits_for_this_app_and_not_just_any_activity(self):
        """`current_activity` answers the moment the driver knows anything,
        including the app the phone is leaving."""
        import itertools

        driver = self._elsewhere(tappables=6)
        driver.current_package = "com.tellus.evv.v2"
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider"), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            with pytest.raises(RuntimeError, match="did not come to the front"):
                macros.MACROS["inmyteam_login"].run(driver, lambda _k: None)

    def test_a_number_the_app_will_not_take_is_a_failure_not_a_success(self):
        """A rejected number changes the screen too. Reporting success over
        an error message is how a macro teaches somebody to distrust it."""
        import itertools

        from apt_log.secrets import INMYTEAM_PHONE, MemorySecretProvider

        state = {"at": "number"}
        driver = self._driver(state)
        # The app bounces back to the number screen with an error instead of
        # asking for a code.
        self.CODE = '<node text="That number is not registered"/>'
        try:
            with patch("apt_log.macros.wake_display"), \
                 patch("apt_log.secrets.FileSecretProvider",
                       return_value=MemorySecretProvider(
                           **{INMYTEAM_PHONE: "3055550123"})), \
                 patch("apt_log.macros.time.sleep"), \
                 patch("apt_log.macros.time.monotonic",
                       side_effect=itertools.count(step=0.5)):
                with pytest.raises(RuntimeError, match="did not ask for a code"):
                    macros.MACROS["inmyteam_login"].run(driver, lambda _k: None)
        finally:
            del self.CODE

    def test_the_button_is_pressed_and_not_the_screen_it_sits_on(self):
        """Live: the number went in, "Sign in" matched the full-screen root
        because the heading reads "Sign in with your phone number", and
        nothing happened. The button is the tightest node with the words."""
        state = {"at": "number"}
        self._run(state)
        assert state["at"] == "code"
        assert "dead" not in state

    def test_a_code_screen_already_up_is_arrival_not_a_reason_to_start_over(self):
        """Both screens are one EditText and a button. Without this check the
        walk reads the CODE box as the number box, clears whatever she is
        part-way through typing, puts a phone number in its place, and
        presses submit. Found by leaving the phone on the code screen and
        asking what the macro would do next."""
        state = {"at": "code"}
        self._run(state)
        assert state["at"] == "code"
        assert state.get("typed", []) == []
        # And the box she may be part-way through typing into is untouched.
        assert all(not box.clear.called for box in state.get("boxes", []))

    def test_it_signs_itself_in_like_the_other_three(self):
        """It was held back because pressing it texts a real person. What
        changed: the walk is a no-op once the app is already asking for a
        code, so the common repeat costs nothing."""
        from apt_log.secrets import INMYTEAM_PHONE, MemorySecretProvider

        provider = MemorySecretProvider(**{INMYTEAM_PHONE: "3055550123"})
        assert (macros.auth_macro_for("com.inmyteam.inmyteam", provider)
                == "inmyteam_login")

    def test_no_number_stored_means_no_automatic_anything(self):
        from apt_log.secrets import MemorySecretProvider

        assert macros.auth_macro_for("com.inmyteam.inmyteam",
                                     MemorySecretProvider()) is None

    def test_a_macro_that_texts_somebody_gets_the_long_cooldown(self):
        """Ninety seconds is right for a wasted retry and wrong for one that
        puts another message on a real person's phone."""
        assert "inmyteam_login" in macros.SENDS_A_MESSAGE
        assert macros.SMS_AUTH_COOLDOWN >= 10 * 60

    def test_the_tile_is_what_runs_it(self):
        from apt_log.ui.app import PHONE_APPS

        tile = next(a for a in PHONE_APPS if a["id"] == "inmyteam")
        assert tile["macro"] == "inmyteam_login"
        assert tile["open"] == "open_inmyteam"


class TestInMyTeamIsRecognisedByItsWords:
    """This app has ONE activity. Splash, phone number, code and the
    signed-in app all live under `mainactivity`, so the atlas cannot tell
    them apart, and there is no password field anywhere in the walk for the
    capture refusals to fire on. Its own words are the only signal it gives —
    the same shape of answer the Chrome rule in auth_macro_for needed."""

    def _doc(self, *words, app="com.inmyteam.inmyteam"):
        return {"app": app, "statics": [{"txt": w} for w in words],
                "elements": []}

    def test_the_splash_is_asking_to_be_signed_in(self):
        assert macros.wants_to_sign_in(
            self._doc("THE FUTURE of home care agencies",
                      "Let’s Get Started")) is True

    def test_the_number_screen_is_asking_too(self):
        assert macros.wants_to_sign_in(
            self._doc("Sign in with your phone number",
                      "Enter your cell phone number")) is True

    def test_the_code_screen_is_arrival_not_a_request(self):
        """Treating it as "please sign in" would put the loop back at a
        screen it had already reached — and each lap sends a text."""
        assert macros.wants_to_sign_in(
            self._doc("Verify Your Account",
                      "A text with a code was sent to",
                      "Enter your code", "Verify")) is False

    def test_the_signed_in_app_is_not_asking(self):
        assert macros.wants_to_sign_in(
            self._doc("Visitas", "Beneficiarios", "Mensajes")) is False

    def test_another_apps_screen_is_never_matched(self):
        """The words are loose on purpose; the package is what keeps them
        from reaching across apps."""
        assert macros.wants_to_sign_in(
            self._doc("Sign in with your phone number",
                      app="com.hhaexchange.uma")) is False

    def test_nothing_published_yet_is_not_asking(self):
        assert macros.wants_to_sign_in(None) is False
        assert macros.wants_to_sign_in({}) is False


class TestTheCodeIsAnnounced:
    """The one step in this system nobody can wait out: the code exists only
    on her phone. A portal that sits there silently asking is a portal nobody
    discovers is asking."""

    def test_reaching_the_code_screen_sends_a_notification(self):
        """BY PUSH, which is now the only road it takes. The relay carried a
        copy until the controller learned to read the code off the handset's
        own SIM and type it unaided — at which point a public topic was being
        told a code was wanted that nobody had to do anything about."""
        sent = []
        with patch("apt_log.push.send",
                   side_effect=lambda t, b, url="", tag="": (
                       sent.append((b, url)) or 1)):
            macros._say_the_code_is_waiting()
        assert len(sent) == 1
        message, url = sent[0]
        assert "code" in message.lower()
        # Tappable, and landing on the screen the code is for. This line read
        # `endswith("/app")` while its own comment said "straight to the
        # field", and the comment was the part that was wrong: /app is the app
        # picker. Reported from the field as the notification opening the page
        # with all the tiles on it.
        assert url.endswith(macros.CODE_DEEP_LINK)
        assert "view=screen" in url

    def test_the_link_is_a_name_a_phone_can_actually_open(self):
        """It was a bare host first, and `tailscale serve` holds a
        certificate for the node's WHOLE MagicDNS name — so the bare one
        fails validation instead of resolving to something friendlier. A tap
        that goes nowhere, on the one notification whose entire job is to be
        tapped."""
        from urllib.parse import urlparse

        parsed = urlparse(macros.PORTAL_URL)
        assert parsed.scheme == "https"
        assert parsed.hostname and parsed.hostname.count(".") >= 2, (
            f"{parsed.hostname!r} is not fully qualified")
        assert parsed.path == "/app"

    def test_it_carries_no_patient_and_no_code(self):
        """It goes to a public relay and lands on a lock screen. Neither is a
        place for a name, and there is no code to carry — that is the point
        of asking."""
        message = macros.CODE_WAITING
        assert not any(ch.isdigit() for ch in message)
        for leak in ("patient", "paciente", "visit", "visita"):
            assert leak not in message.lower()

    def test_a_notification_that_cannot_be_sent_never_fails_the_sign_in(self,
                                                                        tmp_path):
        """The sign-in is the job; telling somebody about it is not. A push
        service that is down must not take the walk with it."""
        with patch.object(macros, "TOLD_PATH", tmp_path / "told.json"), \
                patch("apt_log.push.send", side_effect=OSError("no network")):
            macros._say_the_code_is_waiting()   # does not raise
        # And the relay, still used for the machine's OWN failures, swallows
        # its own trouble the same way. The alerter is put BACK for this one
        # assertion: the suite-wide guard points it at a script that is not
        # there, which would answer False before ever reaching the branch
        # this is about.
        from apt_log import notify

        real = (Path(__file__).resolve().parents[1] / "scripts" / "alert.sh")
        with patch.object(notify, "ALERT_SCRIPT", real), \
                patch("apt_log.notify.subprocess.run",
                      side_effect=OSError("no curl")):
            assert notify.send("anything") is False


class TestUmaWebFormIsTheAsk:
    """Reported live: the tile 'didn't even try'. The macro had run, seen an
    activity that was not the app's 'auth' one, and reported done — while
    the phone sat on the sign-in form, which lives in a Chrome Custom Tab
    under Chrome's own activity name. The form in front IS the ask."""

    def test_a_form_already_in_chrome_is_filled_not_skipped(self):
        import itertools

        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)

        driver = MagicMock()
        driver.current_activity = "org.chromium.chrome.CustomTabActivity"
        driver.current_package = "com.android.chrome"
        provider = MemorySecretProvider(**{APP_USERNAME: "u",
                                           APP_PASSWORD: "p"})
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=provider), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            try:
                macros.MACROS["hhax_uma_login"].run(driver, lambda _k: None)
            except RuntimeError:
                pass    # the mock form is shallow past the fields

        selectors = [c.args[1] for c in driver.find_elements.call_args_list]
        # It went for the form's fields directly — and never hunted for the
        # app's sign-in control inside Chrome, which is not there to find.
        assert any('resource-id="email"' in s for s in selectors)
        assert not any("Iniciar sesi" in s for s in selectors)


class TestChromeIsTheUmaFormSometimes:
    """HHAeXchange+'s session expires into a Chrome Custom Tab. A login
    screen sitting in Chrome is invisible to a package-only rule — the
    session died overnight and nobody was signed back in until a human
    tapped. The screen document's own words say whose form it is."""

    def _provider(self):
        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)
        return MemorySecretProvider(**{APP_USERNAME: "u", APP_PASSWORD: "p"})

    def test_chrome_on_the_hhaexchange_form_arms_the_uma_macro(self):
        doc = {"statics": [{"txt": "secure.hhaexchange.com"}],
               "elements": []}
        assert macros.auth_macro_for("com.android.chrome", self._provider(),
                                     doc=doc) == "hhax_uma_login"

    def test_chrome_anywhere_else_is_nobody(self):
        doc = {"statics": [{"txt": "accounts.example.com"}], "elements": []}
        assert macros.auth_macro_for("com.android.chrome", self._provider(),
                                     doc=doc) is None

    def test_chrome_without_a_document_is_nobody(self):
        assert macros.auth_macro_for("com.android.chrome",
                                     self._provider()) is None

    def test_the_expired_session_in_chrome_fires_auto_auth(self, tmp_path):
        import datetime as dt

        (tmp_path / "screen.json").write_text(json.dumps({
            "app": "com.android.chrome", "screen": "unknown",
            "blocked": "password_field",
            "at": dt.datetime.now().isoformat(),
            "statics": [{"txt": "secure.hhaexchange.com"}],
            "elements": []}))
        (tmp_path / "viewers.json").write_text(json.dumps({"n": 1}))
        runner = macros.Runner(tmp_path / "req.json", tmp_path / "status.json",
                               screen_path=tmp_path / "screen.json",
                               viewers_path=tmp_path / "viewers.json",
                               secrets=self._provider())
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is True
        assert execute.call_args.args[0] == "hhax_uma_login"


class TestExpiryDialogsAreTheAsk:
    """The phone parks on 'your session ended' until a human taps — the
    owner's screenshot, every morning. A dialog whose wording is recognised
    as expiry is itself the request to sign back in; its only meaningful
    exit leads to the login screen, and the app's auth macro knows the way
    from there. Unrecognised dialogs stay untouched, as everywhere."""

    def _provider(self):
        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)
        return MemorySecretProvider(**{APP_USERNAME: "u", APP_PASSWORD: "p"})

    def _runner(self, tmp_path, doc):
        import datetime as dt

        doc.setdefault("at", dt.datetime.now().isoformat())
        (tmp_path / "screen.json").write_text(json.dumps(doc))
        (tmp_path / "viewers.json").write_text(json.dumps({"n": 1}))
        return macros.Runner(tmp_path / "req.json", tmp_path / "status.json",
                             screen_path=tmp_path / "screen.json",
                             viewers_path=tmp_path / "viewers.json",
                             secrets=self._provider())

    def test_the_uma_expiry_dialog_fires_its_auth_macro(self, tmp_path):
        runner = self._runner(tmp_path, {
            "app": "com.hhaexchange.uma", "screen": "home", "blocked": "",
            "statics": [{"txt": "Desconectado"},
                        {"txt": "Se ha cerrado la sesión debido a 15 minutos"},
                        {"txt": "Regresar al inicio de sesión"}],
            "elements": []})
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is True
        assert execute.call_args.args[0] == "hhax_uma_login"

    def test_a_retired_apps_expiry_alert_fires_nothing(self, tmp_path):
        """Its wordings stay in the table — they are the record of what that
        app said — but an expired session on an app nobody uses is not a
        request to sign in. It is a phone that should be somewhere else."""
        runner = self._runner(tmp_path, {
            "app": "com.hhaexchange.caregiver", "screen": "home",
            "blocked": "",
            "statics": [{"txt": "Su sesión ha expirado"}], "elements": []})
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()

    def test_the_wordings_are_kept_even_so(self):
        """Deleting them would delete the evidence for how this app behaved,
        which is most of what an archive is for."""
        assert macros.EXPIRY_MARKERS.get("com.hhaexchange.caregiver")

    def test_an_unrecognised_dialog_fires_nothing(self, tmp_path):
        runner = self._runner(tmp_path, {
            "app": "com.hhaexchange.uma", "screen": "home", "blocked": "",
            "statics": [{"txt": "¿Seguro que desea borrar todo?"}],
            "elements": []})
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()

    def test_the_login_page_itself_is_not_an_expiry_dialog(self):
        """'Iniciar sesión' appears on the login screen; the legacy marker
        list must not treat a whole login page as a dialog."""
        doc = {"app": "com.hhaexchange.caregiver",
               "statics": [{"txt": "Iniciar sesión"}], "elements": []}
        assert macros.expiry_on_screen(doc) is False


class TestAliveSessionSurvivesTheColdResume:
    """HHAeXchange+ passes THROUGH its auth activity on every cold resume
    while it checks the stored session. The first version read that flash
    as 'asked to sign in' and opened the web form over a live session —
    the owner's report: 'I just left the app, it should still have an
    active session.'"""

    def test_settling_on_home_ends_the_macro_without_a_tap(self):
        import itertools

        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)

        driver = MagicMock()
        driver.current_package = "com.hhaexchange.uma"
        # The resume arc: auth flashes past, then home settles.
        acts = itertools.chain(
            ["com.hhaexchange.uma.AuthenticationActivity"] * 4,
            itertools.repeat("com.hhaexchange.uma.HomeActivity"))
        from unittest.mock import PropertyMock
        type(driver).current_activity = PropertyMock(
            side_effect=lambda: next(acts))
        driver.find_elements.return_value = []   # no dialog, no form, no button
        driver.page_source = '<a clickable="true"/>' * 5   # home has content
        provider = MemorySecretProvider(**{APP_USERNAME: "u",
                                           APP_PASSWORD: "p"})
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=provider), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["hhax_uma_login"].run(driver, lambda _k: None)
        # Nothing was ever clicked: the walk ended at "already signed in".
        for call in driver.find_elements.call_args_list:
            pass
        assert not any(
            c for c in driver.method_calls if c[0].endswith(".click"))

    def test_a_single_flash_of_the_sign_in_control_is_not_believed(self):
        """One sighting is a transition frame; two is an offer."""
        import itertools

        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)

        driver = MagicMock()
        driver.current_package = "com.hhaexchange.uma"
        acts = itertools.chain(
            ["com.hhaexchange.uma.AuthenticationActivity"] * 6,
            itertools.repeat("com.hhaexchange.uma.HomeActivity"))
        from unittest.mock import PropertyMock
        type(driver).current_activity = PropertyMock(
            side_effect=lambda: next(acts))

        flash = MagicMock()
        shown = {"n": 0}

        def find_elements(_by, selector):
            if "Iniciar sesi" in selector:
                shown["n"] += 1
                return [flash] if shown["n"] == 1 else []   # one frame only
            return []
        driver.find_elements.side_effect = find_elements
        driver.page_source = '<a clickable="true"/>' * 5
        provider = MemorySecretProvider(**{APP_USERNAME: "u",
                                           APP_PASSWORD: "p"})
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=provider), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["hhax_uma_login"].run(driver, lambda _k: None)
        flash.click.assert_not_called()

    def test_an_empty_tree_is_never_a_signed_in_verdict(self):
        """A freshly woken Compose UI exposes nothing for seconds; the macro
        once read that silence as 'signed in' and reported done over a
        still-open expiry dialog. Nothing on screen is not a verdict — the
        macro must keep watching and fail loudly, never quietly succeed."""
        import itertools

        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)

        driver = MagicMock()
        driver.current_package = "com.hhaexchange.uma"
        driver.current_activity = "com.hhaexchange.uma.HomeActivity"
        driver.find_elements.return_value = []
        driver.page_source = "<hierarchy/>"          # the unready tree
        provider = MemorySecretProvider(**{APP_USERNAME: "u",
                                           APP_PASSWORD: "p"})
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=provider), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            with pytest.raises(RuntimeError):
                macros.MACROS["hhax_uma_login"].run(driver, lambda _k: None)


class TestThePickerThatOpensSlowly:
    """Changing provider makes HHAeXchange+ drop its whole schedule and
    re-ask the server, and on this phone that lands slower than the old wait
    allowed: the macro raised "the provider picker did not open" and the
    picker was on screen when the failure was read, seconds later.

    A wait that is too short does not fail safely here — it reports that a
    navigation did not happen while it is happening, so whatever runs next
    starts against a screen nobody expects.
    """

    PICKER = '<node text="Seleccionar un proveedor"/>'
    ELSEWHERE = '<node text="Programación"/>'

    def _run(self, opens_after: float, published=None):
        """Drive the walk with a picker that appears `opens_after` seconds in.

        `published` is what the FEED's file says — frozen, because the feed
        stops reading the phone while a macro holds the driver. The driver's
        own `page_source` is what actually moves.

        The clock is fictional (fast_clock), so this is about the budget the
        walk allows, not about real seconds.
        """
        from apt_log import feed as feed_mod

        driver = MagicMock()
        seen = {"n": 0}

        def page_source(_self):
            # Each read is one tick of the same 0.5s fake clock the wait uses.
            seen["n"] += 1
            return (self.PICKER if seen["n"] * 0.5 >= opens_after
                    else self.ELSEWHERE)
        type(driver).page_source = property(page_source)

        def screen_for(_focus, tree):
            return "agency" if "Seleccionar un proveedor" in (tree or "") \
                else "home"

        with patch("apt_log.macros._front_package",
                   return_value="com.hhaexchange.uma"), \
             patch("apt_log.macros._tree",
                   return_value=self.ELSEWHERE if published is None
                   else published), \
             patch("apt_log.macros._words", return_value=MagicMock()), \
             patch("apt_log.macros._by_id", return_value=MagicMock()), \
             patch.object(feed_mod, "screen_for", side_effect=screen_for), \
             patch.object(feed_mod, "current_focus", return_value="uma/x"), \
             patch("apt_log.macros.time.sleep"), fast_clock():
            macros._walk_to_agency_picker(driver, lambda _k: None)

    def test_the_picker_it_opened_itself_is_seen(self):
        """THE ACTUAL BUG, and the timeout was not it.

        The wait read the hierarchy the FEED publishes, and the feed stops
        reading the phone while a macro holds the driver. So the tree could
        not change during the walk: the check could only ever pass for a
        picker that was already open before the macro started, and reported
        "did not open" about every picker the walk opened itself — twice,
        with the picker plainly on screen.

        The feed's file here says the phone is somewhere else, for the whole
        walk, exactly as a frozen file would.
        """
        self._run(opens_after=3.0, published=self.ELSEWHERE)

    def test_a_picker_that_takes_its_time_is_still_waited_for(self):
        """Twenty seconds was the old budget, and changing provider makes the
        app drop its whole schedule and re-ask the server. Twenty-five must
        not be a failure."""
        self._run(opens_after=25.0)

    def test_a_picker_that_never_opens_still_fails(self):
        """The wait is longer and looks in a better place; it is not absent.
        A navigation that genuinely did not happen must still say so rather
        than let the next step run against a screen nobody expects."""
        with pytest.raises(RuntimeError, match="picker did not open"):
            self._run(opens_after=10_000.0)


class TestTheFormThatIsStillLoading:
    """The wait ends when the email field APPEARS; the page goes on settling
    behind it. The node seen a frame ago can be replaced before anything is
    typed into it, and a re-read landing in that gap finds nothing.

    Watched live, and the cost is the reason these exist: the macro died on
    `None.clear()` at the signing-in step, so HHAeXchange+ was left on its own
    login form, signed out, with the automatic recovery already spent.
    """

    def _driver(self, email_present):
        """A form whose email field comes and goes as `email_present` says.

        `email_present` is called once per lookup and answers whether the
        field is there for that one. Everything else on the form is steady.
        """
        driver = MagicMock()
        driver.current_package = "com.hhaexchange.uma"
        driver.current_activity = "com.hhaexchange.uma.AuthenticationActivity"
        driver.page_source = '<a clickable="true"/>' * 5
        box = MagicMock()
        pw = MagicMock()
        pw.rect = {"x": 90, "y": 800, "width": 900, "height": 90}
        submit = MagicMock()
        submit.rect = {"x": 90, "y": 1100, "width": 900, "height": 110}

        def submitted():
            # Chrome hands back and the app settles on home, which is what
            # the macro's own closing check waits for.
            driver.current_activity = "com.hhaexchange.uma.HomeActivity"
        submit.click.side_effect = submitted

        def find_elements(_by, selector):
            if '@resource-id="email"' in selector:
                return [box] if email_present() else []
            if '@resource-id="password"' in selector:
                return [pw]
            return []
        driver.find_elements.side_effect = find_elements
        driver.find_elements_by_class_name = None
        return driver, box, submit

    def _run(self, driver, submit):
        import itertools

        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)

        real = driver.find_elements.side_effect

        def find_elements(by, selector):
            if by == "class name":
                return [submit]
            return real(by, selector)
        driver.find_elements.side_effect = find_elements
        provider = MemorySecretProvider(**{APP_USERNAME: "u",
                                           APP_PASSWORD: "p"})
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=provider), \
             patch("apt_log.macros.dismiss_autofill", return_value=True), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["hhax_uma_login"].run(driver, lambda _k: None)

    def test_a_field_that_blinks_is_waited_for_not_crashed_on(self):
        """The exact live failure: present when the loop looks, gone when the
        typing looks, back a moment later."""
        seen = {"n": 0}

        def email_present():
            seen["n"] += 1
            return seen["n"] != 2          # there, gone, there again

        driver, box, submit = self._driver(email_present)
        self._run(driver, submit)
        box.clear.assert_called_once()
        box.send_keys.assert_called_once_with("u")

    def test_a_field_that_never_returns_says_which_one(self):
        """An AttributeError names the symptom and hides the cause. A form
        that genuinely never offers the field should say so."""
        seen = {"n": 0}

        def email_present():
            seen["n"] += 1
            return seen["n"] == 1          # the one sighting, then never

        driver, box, submit = self._driver(email_present)
        with pytest.raises(RuntimeError, match="email"):
            self._run(driver, submit)

    def test_a_field_that_goes_stale_mid_typing_is_looked_up_again(self):
        """The same swap can land BETWEEN finding the node and using it,
        which is a stale reference rather than a missing one. One situation,
        one answer: look again, once."""
        from selenium.common.exceptions import StaleElementReferenceException

        driver, box, submit = self._driver(lambda: True)
        box.send_keys.side_effect = [StaleElementReferenceException(), None,
                                     None]
        self._run(driver, submit)
        assert box.send_keys.call_count >= 2


class TestTheDialogThatDismissesItself:
    """The inactivity countdown dialog runs out and swaps the screen
    between the macro reading it and tapping it — seen live as a
    StaleElementReferenceException at the clearing step, which failed the
    whole sign-in. A dialog that left on its own needed no dismissing."""

    def test_a_stale_dialog_is_read_again_not_fatal(self):
        from selenium.common.exceptions import StaleElementReferenceException

        from apt_log.screens import login as login_mod
        from apt_log.screens import session as session_mod

        class Reached(Exception):
            pass

        driver = MagicMock()
        with patch.object(session_mod, "modal_message",
                          side_effect=["Se cerrará la sesión por inactividad",
                                       ""]), \
             patch.object(session_mod, "is_expired", return_value=True), \
             patch.object(session_mod, "dismiss",
                          side_effect=StaleElementReferenceException("gone")), \
             patch.object(login_mod, "authenticate_if_needed",
                          side_effect=Reached), \
             patch("apt_log.macros.wake_display"), \
             patch("apt_log.macros.time.sleep"):
            with pytest.raises(Reached):
                macros._hhax_legacy_login(driver, lambda _k: None)


class TestMigrationPitch:
    """After sign-in the legacy app parks on a webview pitching
    HHAeXchange+, and Back RETREATS to the login screen (walked live) —
    so the macro takes the page's own mid-shift recommendation,
    «Recordarme más tarde». The webview's mood decides the aim: some
    visits it surfaces the button by name once scrolled, some visits its
    content never reaches the tree and the bottom-anchored coordinate
    tap from the first discovery is all there is. The landing is
    verified either way."""

    def _driver(self, button_after_swipes=None):
        from unittest.mock import PropertyMock

        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 720, "height": 1600}
        state = {"tapped": False, "swipes": 0}
        webview = MagicMock()
        webview.rect = {"x": 11, "y": 75, "width": 698, "height": 1406}
        button = MagicMock()
        button.rect = {"x": 38, "y": 1375, "width": 645, "height": 52}

        def find(_strategy, xpath):
            if "Recordarme" in xpath:
                if (button_after_swipes is not None
                        and state["swipes"] >= button_after_swipes):
                    return [button]
                return []
            return [webview]
        driver.find_elements.side_effect = find
        driver.swipe.side_effect = lambda *_a, **_k: state.__setitem__(
            "swipes", state["swipes"] + 1)

        def activity():
            return ("com.hhaexchange.caregiver.AgencySelectionActivity"
                    if state["tapped"]
                    else "com.hhaexchange.caregiver.MigrationWebViewActivity")
        type(driver).current_activity = PropertyMock(side_effect=activity)
        driver.tap.side_effect = lambda *_a, **_k: state.__setitem__(
            "tapped", True)
        return driver

    def test_the_named_button_is_preferred(self):
        """Seen live: after one swipe the webview exposed «Recordarme más
        tarde» as a real Button. Its own centre is the aim — no blind
        coordinates when the page offers a handle."""
        import itertools

        driver = self._driver(button_after_swipes=1)
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros._skip_migration_pitch(driver, lambda _k: None)
        driver.tap.assert_called_once_with([(360, 1401)])

    def test_a_mute_webview_gets_the_bottom_anchored_tap(self):
        """The first discovery's webview exposed nothing by name; the
        coordinate tap just above its bottom edge is the fallback."""
        import itertools

        driver = self._driver(button_after_swipes=None)
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros._skip_migration_pitch(driver, lambda _k: None)
        driver.tap.assert_called_once_with([(360, 1401)])
        assert driver.swipe.call_count == 3

    def test_a_screen_offering_nothing_fails_loudly(self):
        import itertools
        from unittest.mock import PropertyMock

        driver = self._driver()
        driver.find_elements.side_effect = lambda *_a: []
        type(driver).current_activity = PropertyMock(
            return_value="com.hhaexchange.caregiver.MigrationWebViewActivity")
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            with pytest.raises(RuntimeError, match="nothing to aim at"):
                macros._skip_migration_pitch(driver, lambda _k: None)

    def test_any_other_screen_is_left_alone(self):
        import itertools

        driver = MagicMock()
        driver.current_activity = "com.hhaexchange.caregiver.HomeActivity"
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros._skip_migration_pitch(driver, lambda _k: None)
        driver.tap.assert_not_called()

    def test_a_pitch_that_will_not_close_fails_loudly(self):
        import itertools
        from unittest.mock import PropertyMock

        driver = self._driver()
        driver.tap.side_effect = None            # the tap changes nothing
        type(driver).current_activity = PropertyMock(
            return_value="com.hhaexchange.caregiver.MigrationWebViewActivity")
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            with pytest.raises(RuntimeError, match="did not close"):
                macros._skip_migration_pitch(driver, lambda _k: None)


class TestReadPage:
    """The owner's ask: the front end should have everything a page shows.
    The reading walks the page with mid-screen swipes — they move the page
    and can press nothing — and writes every text line in reading order.
    A reading, not a tappable surface: coordinates below the fold are not
    targets."""

    def test_the_page_is_walked_and_the_lines_stitched(self, tmp_path, monkeypatch):
        monkeypatch.setattr(macros, "SCAN_PATH", tmp_path / "scan.json")
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 720, "height": 1600}
        driver.current_package = "com.hhaexchange.caregiver"
        pages = [
            # already at top: the up-phase sees the same page twice
            '<node class="android.widget.TextView" text="Uno" clickable="false" bounds="[10,100][700,150]"/>',
            '<node class="android.widget.TextView" text="Uno" clickable="false" bounds="[10,100][700,150]"/>',
            # down-phase: overlap ("Dos") dropped, repeats further kept
            '<node class="android.widget.TextView" text="Uno" clickable="false" bounds="[10,100][700,150]"/>'
            '<node class="android.widget.TextView" text="Dos" clickable="false" bounds="[10,200][700,250]"/>',
            '<node class="android.widget.TextView" text="Dos" clickable="false" bounds="[10,80][700,130]"/>'
            '<node class="android.widget.TextView" text="Tres" clickable="false" bounds="[10,200][700,250]"/>',
            '<node class="android.widget.TextView" text="Dos" clickable="false" bounds="[10,80][700,130]"/>'
            '<node class="android.widget.TextView" text="Tres" clickable="false" bounds="[10,200][700,250]"/>',
        ]
        sources = iter(pages)
        type(driver).page_source = property(
            lambda self: next(sources, pages[-1]))
        with patch("apt_log.macros.time.sleep"):
            macros._read_page(driver, lambda _k: None)
        doc = json.loads((tmp_path / "scan.json").read_text())
        assert doc["lines"] == ["Uno", "Dos", "Tres"]
        assert doc["app"] == "com.hhaexchange.caregiver"

    def test_the_macro_is_registered_with_a_translation_key(self):
        assert macros.MACROS["read_page"].label_key == "macro.read_page"


class TestSwipeFallback:
    """UiAutomator2 refuses W3C action chains now and then while a plain
    `input swipe` on the same device works. The walk falls back instead of
    dying — observed live as half the whole-page walks failing with
    "Unable to perform W3C actions"."""

    def test_a_working_driver_swipes_without_adb(self):
        driver = MagicMock()
        with patch("apt_log.macros.subprocess.run") as run:
            macros._swipe(driver, 360, 900, 500)
        driver.swipe.assert_called_once_with(360, 900, 360, 500, 260)
        run.assert_not_called()

    def test_a_w3c_refusal_falls_back_to_adb(self):
        driver = MagicMock()
        driver.swipe.side_effect = Exception("Unable to perform W3C actions")
        with patch("apt_log.macros.subprocess.run") as run:
            macros._swipe(driver, 360, 900, 500)
        run.assert_called_once()
        assert run.call_args.args[0] == [
            "adb", "shell", "input", "swipe", "360", "900", "360", "500", "260"]


class TestMaybeStitch:
    """The walk fires itself, so its gates carry the safety argument: only a
    watched, unblocked, scrollable care-app page, never twice in quick
    succession, and never system UI."""

    def _runner(self, tmp_path, app="com.hhaexchange.caregiver",
                screen="home", fid="abc123", activity="homeactivity",
                scrollable=True):
        viewers = tmp_path / "viewers.json"
        viewers.write_text(json.dumps({"n": 1}), encoding="utf-8")
        screen_doc = tmp_path / "screen.json"
        screen_doc.write_text(json.dumps({
            "id": fid, "app": app, "screen": screen, "blocked": "",
            "activity": activity, "scrollable": scrollable,
            "full": False}), encoding="utf-8")
        return macros.Runner(status_path=tmp_path / "status.json",
                             screen_path=screen_doc, viewers_path=viewers)

    def _repoint(self, runner, tmp_path, **kw):
        doc = json.loads(runner._screen_path.read_text(encoding="utf-8"))
        doc.update(kw)
        runner._screen_path.write_text(json.dumps(doc), encoding="utf-8")

    def test_a_care_app_page_is_walked(self, tmp_path):
        runner = self._runner(tmp_path)
        with patch("apt_log.resident.run", return_value=True) as walk:
            assert runner.maybe_stitch() is True
        walk.assert_called_once()

    def test_a_page_not_calling_itself_scrollable_is_still_scanned(self, tmp_path):
        """Compose screens lie about scrollability, and the owner's spec is
        that no page leaves anyone wondering: the walk itself discovers
        whether there is more, and a one-screen page publishes as the
        whole page — which is exactly what it is."""
        runner = self._runner(tmp_path, scrollable=False)
        with patch("apt_log.resident.run", return_value=True) as walk:
            assert runner.maybe_stitch() is True
        walk.assert_called_once()

    def test_a_page_transition_pays_no_cooldown(self, tmp_path):
        """Waiting out a floor on a FRESH page read as 'the front end is
        missing things'. The floor binds only the page it was armed on."""
        runner = self._runner(tmp_path)
        with patch("apt_log.resident.run", return_value=True) as walk:
            assert runner.maybe_stitch() is True
            self._repoint(runner, tmp_path, activity="visitdetailactivity",
                          id="def456")
            assert runner.maybe_stitch() is True
        assert walk.call_count == 2

    def test_a_fresh_tap_defers_the_scan(self, tmp_path):
        """No scanning over her fingers: a tap seconds ago means someone is
        driving the phone, and the walk waits its turn."""
        from apt_log import feed as feed_mod

        runner = self._runner(tmp_path)
        (tmp_path / feed_mod.POKE_NAME).write_text("now", encoding="utf-8")
        with patch("apt_log.resident.run") as walk:
            assert runner.maybe_stitch() is False
        walk.assert_not_called()

    def test_system_ui_is_never_walked(self, tmp_path):
        """Seen live: the walker swiping through the notification shade —
        system UI nobody asked to read, on a phone nobody is holding."""
        runner = self._runner(tmp_path, app="com.android.systemui")
        with patch("apt_log.resident.run") as walk:
            assert runner.maybe_stitch() is False
        walk.assert_not_called()

    def test_the_cooldown_stops_back_to_back_walks(self, tmp_path):
        """A page whose text ticks re-hashes every frame; without a floor
        between attempts the phone scrolls itself over and over."""
        runner = self._runner(tmp_path)
        with patch("apt_log.resident.run", return_value=True) as walk:
            assert runner.maybe_stitch() is True
            assert runner.maybe_stitch() is False
        walk.assert_called_once()

    def test_a_transient_failure_is_also_held_to_the_cooldown(self, tmp_path):
        """Transient failures are not latched to the frame — but they must
        not retry every poll tick either, or a dying session animates the
        phone once a second."""
        runner = self._runner(tmp_path)
        with patch("apt_log.resident.run",
                   side_effect=RuntimeError("no Appium session")) as walk:
            assert runner.maybe_stitch() is False
            assert runner.maybe_stitch() is False
        walk.assert_called_once()

    def _folds_statics(self, n=3, today=True):
        mark = " (Hoy)" if today else ""
        out = [{"cls": "TextView", "b": [9, 347 + i*300, 98, 363 + i*300],
                "txt": f"agosto {17+i}, 2026" + (mark if i == 0 else "")}
               for i in range(n)]
        out += [{"cls": "TextView", "b": [25, 400 + i*40, 142, 416 + i*40],
                 "txt": f"linea {i}"} for i in range(4)]
        return out

    def test_returning_to_the_schedule_is_a_fresh_page(self, tmp_path):
        """Compose keeps every page in one activity, so (app, activity)
        cannot see schedule -> details -> Back. The page's own shape can:
        the schedule shows a run of date headers, the details page does
        not, and a change in foldability IS a page transition — the walk
        runs immediately, expansion allowed (assume_top on)."""
        runner = self._runner(tmp_path, app="com.hhaexchange.uma",
                              fid="sched1")
        self._repoint(runner, tmp_path, statics=self._folds_statics())
        walks = []
        with patch("apt_log.resident.run",
                   side_effect=lambda work: walks.append(True) or True):
            assert runner.maybe_stitch() is True           # schedule
            self._repoint(runner, tmp_path, fid="details1",
                          statics=[{"cls": "TextView",
                                    "b": [25, 400 + i*40, 142, 416 + i*40],
                                    "txt": f"detalle {i}"} for i in range(6)])
            assert runner.maybe_stitch() is True           # details, no wait
            self._repoint(runner, tmp_path, fid="sched2",
                          statics=self._folds_statics())
            assert runner.maybe_stitch() is True           # back: no wait
        assert len(walks) == 3

    def test_closing_a_card_stays_within_the_cooldown(self, tmp_path):
        """Folding a card changes the frame but not the page's shape: not
        a transition, so the floor holds and nothing re-expands over her
        hand."""
        runner = self._runner(tmp_path, app="com.hhaexchange.uma",
                              fid="sched1")
        self._repoint(runner, tmp_path, statics=self._folds_statics())
        with patch("apt_log.resident.run", return_value=True) as walk:
            assert runner.maybe_stitch() is True
            self._repoint(runner, tmp_path, fid="sched-closed",
                          statics=self._folds_statics())
            assert runner.maybe_stitch() is False
        walk.assert_called_once()

    def test_a_sparse_transition_tree_is_no_verdict(self, tmp_path):
        """A mid-transition frame publishes almost nothing; reading it as
        "not foldable" would make the settled schedule look like a fresh
        page and re-expand what she closed."""
        runner = self._runner(tmp_path, app="com.hhaexchange.uma",
                              fid="sched1")
        self._repoint(runner, tmp_path, statics=self._folds_statics())
        with patch("apt_log.resident.run", return_value=True) as walk:
            assert runner.maybe_stitch() is True
            self._repoint(runner, tmp_path, fid="blank",
                          statics=[{"cls": "TextView", "b": [9, 40, 98, 56],
                                    "txt": "cargando"}])
            assert runner.maybe_stitch() is False   # sparse: cooldown holds
            self._repoint(runner, tmp_path, fid="sched-settled",
                          statics=self._folds_statics())
            assert runner.maybe_stitch() is False   # same shape: still held
        walk.assert_called_once()


class TestSkipPreamble:
    """A freshly-entered page is already at its top; only a re-scan pays
    the scroll-to-top probe. The probe swipe plus its settle was pure
    latency on the common case (a tab tapped, an activity opened)."""

    def _driver(self):
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 720, "height": 1600}
        driver.current_package = "com.hhaexchange.uma"
        src = ('<node class="android.widget.TextView" text="Uno" '
               'clickable="false" bounds="[10,100][700,150]"/>')
        type(driver).page_source = property(lambda self: src)
        return driver

    def test_a_fresh_page_skips_the_scroll_to_top(self, tmp_path, monkeypatch):
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        driver = self._driver()
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._scroll_to_top") as to_top:
            macros._stitch_walk(driver, assume_top=True)
        to_top.assert_not_called()

    def test_a_rescan_still_scrolls_to_top(self, tmp_path, monkeypatch):
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        driver = self._driver()
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._scroll_to_top") as to_top:
            macros._stitch_walk(driver, assume_top=False)
        to_top.assert_called_once()


class TestWarmSweep:
    """After a sign-in, the app's other tabs have never been opened, so
    their scans cannot exist. The sweep opens each once — non-committing —
    and yields the phone the instant a real action is waiting."""

    def _driver(self, tabs=3):
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 720, "height": 1600}
        driver.current_package = "com.hhaexchange.uma"
        labels = ["Programación", "Pacientes", "Menú", "Más"][:tabs]
        nodes = "".join(
            f'<node class="android.widget.TextView" text="{lbl}" '
            f'clickable="false" bounds="[{i*240},1427][{i*240+200},1475]"/>'
            for i, lbl in enumerate(labels))
        type(driver).page_source = property(lambda self: nodes)
        return driver

    def test_each_sibling_tab_is_opened_once(self, tmp_path, monkeypatch):
        """Slot 0 is the landing tab — already in front, already scanned;
        the sweep warms the others and comes home."""
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        driver = self._driver(tabs=3)
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._stitch_walk", return_value=True) as walk:
            warmed = macros._warm_sweep(driver, tmp_path / "req.json",
                                        tmp_path / "deep.json",
                                        tmp_path / "poke")
        assert warmed == 2
        assert walk.call_count == 2

    def test_a_screen_without_tabs_is_left_alone(self, tmp_path, monkeypatch):
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        driver = self._driver(tabs=1)
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._stitch_walk", return_value=True) as walk:
            assert macros._warm_sweep(driver, tmp_path / "req.json",
                                      tmp_path / "deep.json",
                                      tmp_path / "poke") == 0
        walk.assert_not_called()

    def test_a_waiting_request_stops_the_sweep(self, tmp_path, monkeypatch):
        """She tapped something: the sweep yields the phone at once."""
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        req = tmp_path / "req.json"
        req.write_text("{}", encoding="utf-8")
        driver = self._driver(tabs=3)
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._stitch_walk", return_value=True) as walk:
            macros._warm_sweep(driver, req, tmp_path / "deep.json",
                               tmp_path / "poke")
        walk.assert_not_called()

    def test_warming_is_disabled_so_a_login_does_not_arm_it(self, tmp_path):
        """Warming is off (WARM_ENABLED False): it stranded the owner on a
        settings sub-page. A login must not arm the autonomous sweep."""
        assert macros.WARM_ENABLED is False
        runner = macros.Runner(status_path=tmp_path / "s.json")
        with patch("apt_log.resident.run"), \
             patch("apt_log.ui.mirror.publish"):
            runner.execute("hhax_uma_login", "rid1")
        assert runner._warm_app is None

    def test_the_arming_still_gates_on_a_login_name(self, tmp_path):
        """The gate itself is intact for when warming is re-enabled."""
        runner = macros.Runner(status_path=tmp_path / "s.json")
        with patch("apt_log.resident.run"), \
             patch("apt_log.ui.mirror.publish"), \
             patch("apt_log.macros.WARM_ENABLED", True):
            runner.execute("hhax_uma_login", "rid1")
        assert runner._warm_app == "hhax_uma_login"


class TestWarmReturnHome:
    """Home is 'the leftmost tab is selected', detected by the selected
    tab having no clickable container — never a remembered frame (the app
    changes those) and never Back (that walked out of the app to the
    launcher, seen live landing on Google)."""

    def _bar(self, selected):
        """A three-tab bar with `selected` (0-based) the tab in front."""
        labels = ["Programación", "Pacientes", "Menú"]
        parts = []
        for i, lbl in enumerate(labels):
            x = i * 240
            parts.append(f'<node class="android.widget.TextView" text="{lbl}" '
                         f'clickable="false" bounds="[{x},1427][{x+200},1475]"/>')
            if i != selected:            # the selected tab has no container
                parts.append('<node class="android.view.View" clickable="true" '
                             f'bounds="[{x},1312][{x+200},1492]"/>')
        return "".join(parts)

    def test_it_taps_until_the_leftmost_tab_is_selected(self):
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 720, "height": 1600}
        state = {"src": self._bar(selected=2)}   # parked on Menú
        type(driver).page_source = property(lambda self: state["src"])
        driver.tap.side_effect = lambda *_a: state.__setitem__(
            "src", self._bar(selected=0))        # a tap returns to schedule
        with patch("apt_log.macros.time.sleep"):
            macros._return_to_landing(driver)
        driver.tap.assert_called_once()          # one tap, then home

    def test_a_screen_without_a_tab_bar_is_never_backed_out_of(self):
        """No Back: a sub-page with no visible tab bar is left as-is rather
        than escaped into the launcher."""
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 720, "height": 1600}
        type(driver).page_source = property(
            lambda self: '<node class="android.widget.Button" clickable="true" '
                         'bounds="[0,300][720,400]"/>')
        with patch("apt_log.macros.time.sleep"):
            macros._return_to_landing(driver)
        driver.tap.assert_not_called()
        driver.back.assert_not_called()


class TestTabAim:
    """Tapping a Compose tab's caption does nothing (verified live); the
    clickable container up in the icon zone is where the tap takes. So the
    labels enumerate the slots but the container is the aim."""

    def test_the_clickable_container_is_the_tap_point_not_the_label(self):
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 720, "height": 1600}
        # A HHAeXchange+ tab bar: Programación selected (no container),
        # Pacientes and Menú clickable containers higher than their labels.
        src = (
            '<node class="android.widget.TextView" text="Programación" '
            'clickable="false" bounds="[0,1427][228,1475]"/>'
            '<node class="android.widget.TextView" text="Pacientes" '
            'clickable="false" bounds="[268,1427][452,1475]"/>'
            '<node class="android.widget.TextView" text="Menú" '
            'clickable="false" bounds="[552,1427][659,1475]"/>'
            '<node class="android.view.View" clickable="true" '
            'bounds="[246,1312][474,1492]"/>'          # Pacientes container
            '<node class="android.view.View" clickable="true" '
            'bounds="[492,1312][720,1492]"/>')         # Menú container
        type(driver).page_source = property(lambda self: src)
        slots = macros._tab_slots(driver)
        assert len(slots) == 3
        # Pacientes and Menú: the container centre, up in the icon zone.
        assert slots[1] == {"point": (360, 1402), "selected": False}
        assert slots[2] == {"point": (606, 1402), "selected": False}
        # Programación is selected and so has no container of its own. Its
        # aim is BORROWED FROM ITS NEIGHBOURS rather than guessed: the tabs
        # share one row, so their container centre is its container centre.
        # This used to be "forty pixels above the caption", which is the
        # icon zone only on a 720-wide screen at this phone's density.
        assert slots[0] == {"point": (114, 1402), "selected": True}
        assert slots[0]["point"][1] == slots[1]["point"][1]

    def test_the_borrowed_aim_holds_at_another_resolution(self):
        """The point of the change. Same bar, same proportions, a 1080-wide
        panel: the selected tab still lands on its neighbours' row instead of
        forty pixels above a caption that is now further from its icon."""
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 1080, "height": 2400}
        src = (
            '<node class="android.widget.TextView" text="Programación" '
            'clickable="false" bounds="[0,2140][342,2212]"/>'
            '<node class="android.widget.TextView" text="Pacientes" '
            'clickable="false" bounds="[402,2140][678,2212]"/>'
            '<node class="android.view.View" clickable="true" '
            'bounds="[369,1968][711,2238]"/>')       # Pacientes container
        type(driver).page_source = property(lambda self: src)
        slots = macros._tab_slots(driver)
        assert len(slots) == 2
        assert slots[0]["selected"] is True
        assert slots[0]["point"][1] == slots[1]["point"][1] == 2103

    def test_a_lone_tab_falls_back_to_its_own_caption(self):
        """Nothing to borrow from. A one-tab bar is not a bar worth
        sweeping, so the honest fallback beats inventing an offset."""
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 720, "height": 1600}
        src = ('<node class="android.widget.TextView" text="Solo" '
               'clickable="false" bounds="[0,1427][228,1475]"/>')
        type(driver).page_source = property(lambda self: src)
        slots = macros._tab_slots(driver)
        assert slots == [{"point": (114, 1427), "selected": True}]


class TestWarmWaitsForTabBar:
    """The sign-in's activate_app can leave the app mid-reload when the
    sweep starts — seen live warming 0 because the tab bar was not yet
    drawn. The sweep waits for it rather than giving up."""

    def test_a_late_tab_bar_is_waited_for(self, tmp_path, monkeypatch):
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        bar = "".join(
            f'<node class="android.widget.TextView" text="T{i}" '
            f'clickable="false" bounds="[{i*240},1427][{i*240+200},1475]"/>'
            for i in range(3))
        seq = ["", "", bar]              # blank while reloading, then the bar
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 720, "height": 1600}
        state = {"i": 0}

        def src(_self):
            i = min(state["i"], len(seq) - 1)
            state["i"] += 1
            return seq[i]
        type(driver).page_source = property(src)

        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=[0, 1, 2, 3, 4, 5, 6, 7]), \
             patch("apt_log.macros._stitch_walk", return_value=True) as walk, \
             patch("apt_log.macros._return_to_landing"):
            warmed = macros._warm_sweep(driver, tmp_path / "r", tmp_path / "d",
                                        tmp_path / "p")
        assert warmed == 2
        assert walk.call_count == 2


class TestScanOwnsTheSession:
    """A scan flags SCAN_ACTIVE so the hierarchy watcher yields the one
    Appium session — the interleaved dumps were what made the scan crawl
    and the live view lurch through the scroll."""

    def test_the_flag_is_set_during_the_walk_and_cleared_after(self, tmp_path, monkeypatch):
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 720, "height": 1600}
        driver.current_package = "com.hhaexchange.uma"
        seen = {}
        src = ('<node class="android.widget.TextView" text="A" '
               'clickable="false" bounds="[10,100][700,150]"/>')
        type(driver).page_source = property(lambda self: src)

        real_swipe = macros._swipe

        def spy_swipe(*a, **k):
            seen["during"] = macros.SCAN_ACTIVE.is_set()
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._swipe", spy_swipe):
            macros.SCAN_ACTIVE.clear()
            macros._stitch_walk(driver, assume_top=True)
        assert seen.get("during") is True          # set while walking
        assert macros.SCAN_ACTIVE.is_set() is False  # cleared after

    def test_the_flag_is_cleared_even_when_the_walk_raises(self, monkeypatch):
        driver = MagicMock()
        driver.get_window_size.side_effect = RuntimeError("session gone")
        macros.SCAN_ACTIVE.clear()
        with pytest.raises(RuntimeError):
            macros._stitch_walk(driver, assume_top=True)
        assert macros.SCAN_ACTIVE.is_set() is False


class TestAccordionScan:
    """The scan opens the schedule's folded visit cards as it walks.

    A collapsed card hides its EVV records and details button; the owner
    asked for the opposite ("open accordion elements so we get an accurate
    front end"). The chevron glyph is the state signal, verified live:
    collapsed it stands taller than wide at the row's trailing edge,
    expanded the same glyph is drawn rotated. Taps are budgeted, gated to
    the proven app and to a page showing a run of date headers, and backed
    out of the moment a tap navigates instead of unfolding."""

    W, H = 720, 1600
    CHEV = "\uf054"

    def _dates(self, n=3):
        # The first header is today's, marked the way the app marks it.
        return "".join(
            f'<node class="android.widget.TextView" '
            f'text="agosto {17+i}, 2026{" (Hoy)" if i == 0 else ""}" '
            f'clickable="false" bounds="[9,{347+i*300}][98,{363+i*300}]"/>'
            for i in range(n))

    def _card(self, y, name, folded=True, details=False):
        chev = (f'<node class="android.widget.TextView" text="{self.CHEV}" '
                f'clickable="false" bounds="[694,{y+3}][700,{y+14}]"/>'
                if folded else
                f'<node class="android.widget.TextView" text="{self.CHEV}" '
                f'clickable="false" bounds="[692,{y+6}][703,{y+12}]"/>')
        extra = ('<node class="android.widget.TextView" '
                 f'text="Registros de entrada de EVV 6:00 a. m." '
                 f'clickable="false" bounds="[45,{y+83}][253,{y+99}]"/>'
                 if details else "")
        return (f'<node class="android.view.View" clickable="true" '
                f'bounds="[25,{y}][700,{y+32}]"/>'
                f'<node class="android.widget.TextView" text="{name}" '
                f'clickable="false" bounds="[25,{y}][142,{y+16}]"/>'
                + chev + extra)

    # Where each fake page lives, because the back-out asks. A page that
    # NAVIGATED is on another activity; a page that merely redrew is on the
    # same one, and telling those apart is the whole of the guard below.
    ACTIVITIES = {"elsewhere": ".VisitDetailActivity"}

    def _driver(self, state, pages, package="com.hhaexchange.uma"):
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": self.W, "height": self.H}
        driver.current_package = package
        type(driver).page_source = property(
            lambda _self: pages[state["page"]])
        type(driver).current_activity = property(
            lambda _self: self.ACTIVITIES.get(state["page"], ".HomeActivity"))
        return driver

    def test_a_folded_card_is_opened_and_its_contents_scanned(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        pages = {
            "collapsed": self._dates() + self._card(401, "NIEVES C MASTRAPA"),
            "expanded": self._dates() + self._card(
                401, "NIEVES C MASTRAPA", folded=False, details=True),
        }
        state = {"page": "collapsed"}
        driver = self._driver(state, pages)

        def tap(x, y):
            assert (x, y) == (362, 417)     # the folded row's centre
            state["page"] = "expanded"

        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy", side_effect=tap) as tapped:
            assert macros._stitch_walk(driver, assume_top=True) is True
        tapped.assert_called_once()
        written = "".join(p.read_text() for p in (tmp_path / "stitched").glob("*.json"))
        assert "Registros de entrada de EVV" in written

    def test_a_tap_that_navigates_is_backed_out_of(self, tmp_path, monkeypatch):
        """The guard: an unfolded card keeps the page's dates and chevrons;
        a page missing them is wherever the tap went instead. One Back
        returns, and the walk stops trusting taps."""
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        schedule = self._dates() + "".join(
            self._card(401 + i * 60, f"PACIENTE {i}") for i in range(4))
        pages = {
            "collapsed": schedule,
            "elsewhere": ('<node class="android.widget.TextView" text="Detalle" '
                          'clickable="false" bounds="[25,401][142,417]"/>'),
        }
        state = {"page": "collapsed"}
        driver = self._driver(state, pages)

        def tap(x, y):
            state["page"] = "elsewhere"

        def back(code):
            assert code == 4
            state["page"] = "collapsed"

        driver.press_keycode.side_effect = back
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy", side_effect=tap) as tapped:
            assert macros._stitch_walk(driver, assume_top=True) is True
        tapped.assert_called_once()          # never a second gamble
        driver.press_keycode.assert_called_once_with(4)

    def test_a_page_that_only_redrew_is_not_backed_out_of(
            self, tmp_path, monkeypatch):
        """BACK AT A ROOT CLOSES THE APP, and the schedule IS the root.

        The guard reads chevrons, and chevrons can change without anything
        navigating — at which point a bare Back is not the fix, it is the
        bug: it walks the phone out of the app somebody is working in and
        into whichever care app was behind it. Watched happen twice in five
        minutes. Same activity means the tap went nowhere; there is nothing
        to back out of.
        """
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        schedule = self._dates() + "".join(
            self._card(401 + i * 60, f"PACIENTE {i}") for i in range(4))
        pages = {
            "collapsed": schedule,
            # The dates survive, the chevrons do not: the guard fires, but
            # the phone never left the page.
            "chevronless": self._dates() + "".join(
                f'<node class="android.view.View" clickable="true" '
                f'bounds="[25,{401 + i * 60}][700,{433 + i * 60}]"/>'
                for i in range(4)),
        }
        state = {"page": "collapsed"}
        driver = self._driver(state, pages)

        def tap(_x, _y):
            state["page"] = "chevronless"

        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy", side_effect=tap):
            assert macros._stitch_walk(driver, assume_top=True) is True
        driver.press_keycode.assert_not_called()

    def test_a_back_that_leaves_the_app_brings_it_straight_back(
            self, tmp_path, monkeypatch):
        """One Back returns from a detail page; the same Back one step
        further out closes the app. The scan is a reader, and ending up in
        another app is not an outcome a reader is allowed to have."""
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        schedule = self._dates() + "".join(
            self._card(401 + i * 60, f"PACIENTE {i}") for i in range(4))
        pages = {
            "collapsed": schedule,
            "elsewhere": ('<node class="android.widget.TextView" text="Detalle" '
                          'clickable="false" bounds="[25,401][142,417]"/>'),
        }
        state = {"page": "collapsed", "pkg": "com.hhaexchange.uma"}
        driver = self._driver(state, pages)
        type(driver).current_package = property(lambda _self: state["pkg"])

        def tap(_x, _y):
            state["page"] = "elsewhere"

        def back(code):
            assert code == 4
            state["pkg"] = "com.inmyteam.inmyteam"   # one step too far
            state["page"] = "collapsed"

        def activate(pkg):
            state["pkg"] = pkg

        driver.press_keycode.side_effect = back
        driver.activate_app.side_effect = activate
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy", side_effect=tap):
            assert macros._stitch_walk(driver, assume_top=True) is True
        driver.activate_app.assert_called_once_with("com.hhaexchange.uma")
        assert state["pkg"] == "com.hhaexchange.uma"

    def test_only_the_proven_app_is_expanded(self, tmp_path, monkeypatch):
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        pages = {"collapsed": self._dates() + self._card(401, "PACIENTE")}
        driver = self._driver({"page": "collapsed"}, pages,
                              package="com.tellus.evv.v2")
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy") as tapped:
            macros._stitch_walk(driver, assume_top=True)
        tapped.assert_not_called()

    def test_a_page_without_a_run_of_dates_is_left_alone(
            self, tmp_path, monkeypatch):
        """One or two dates on screen is any details page — its trailing
        chevrons navigate, and the scan must never walk away from the
        screen it was asked to read."""
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        pages = {"collapsed": self._dates(2) + self._card(401, "PACIENTE")}
        driver = self._driver({"page": "collapsed"}, pages)
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy") as tapped:
            macros._stitch_walk(driver, assume_top=True)
        tapped.assert_not_called()

    def test_an_open_cards_rotated_chevron_is_not_tapped(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        pages = {"collapsed": self._dates() + self._card(
            401, "PACIENTE", folded=False, details=True)}
        driver = self._driver({"page": "collapsed"}, pages)
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy") as tapped:
            macros._stitch_walk(driver, assume_top=True)
        tapped.assert_not_called()

    def test_only_the_first_viewports_folds_are_opened(
            self, tmp_path, monkeypatch):
        """Two designs failed live before this one: opening cards as the
        walk reached them moved content between captures and the stitch
        published duplicated day headers; and a second clean sweep
        corrupted identically, because the app forgets an opened card
        once it scrolls out of view — a fully-open page does not exist to
        be rescanned. Only taps that land before anything is captured are
        stable, so a folded card that appears after the first swipe is
        left as its tappable header row."""
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        pages = {
            "top": self._dates() + self._card(401, "NIEVES C MASTRAPA"),
            "top_open": self._dates() + self._card(
                401, "NIEVES C MASTRAPA", folded=False, details=True),
            "below": self._dates() + self._card(401, "LUCRESIA L PUPO"),
        }
        state = {"page": "top"}
        driver = self._driver(state, pages)

        def tap(x, y):
            state["page"] = "top_open"

        def swipe(*_a, **_kw):
            state["page"] = "below"      # the next viewport scrolls in

        driver.swipe.side_effect = swipe
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy", side_effect=tap) as tapped:
            assert macros._stitch_walk(driver, assume_top=True) is True
        tapped.assert_called_once()      # the below-the-fold card: never

    def test_a_rescan_never_reopens_what_she_closed(self, tmp_path, monkeypatch):
        """Unfolding is part of arriving at a page, never part of watching
        one: a re-scan (assume_top=False) means someone changed the page —
        and if what changed is that she CLOSED a card, a scan that reopens
        it is the phone fighting her hand."""
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        pages = {"collapsed": self._dates() + self._card(401, "PACIENTE")}
        driver = self._driver({"page": "collapsed"}, pages)
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy") as tapped:
            macros._stitch_walk(driver, assume_top=False)
        tapped.assert_not_called()

    def test_only_todays_cards_are_opened_and_all_of_them(
            self, tmp_path, monkeypatch):
        """The owner's scoping: "we just care about today". Every card in
        today's section opens — two patients, three, however many share
        the day — and no card under any other date header is touched."""
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        def page(a_open, b_open):
            return (self._dates()
                    + self._card(401, "LUCRESIA L PUPO",
                                 folded=not a_open, details=a_open)
                    + self._card(501, "NIEVES C MASTRAPA",
                                 folded=not b_open, details=b_open)
                    + self._card(701, "PACIENTE FUTURO"))
        state = {"taps": []}
        pages = {0: page(False, False), 1: page(True, False),
                 2: page(True, True)}
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": self.W, "height": self.H}
        driver.current_package = "com.hhaexchange.uma"
        type(driver).page_source = property(
            lambda _self: pages[len(state["taps"])])

        def tap(x, y):
            state["taps"].append((x, y))

        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy", side_effect=tap):
            assert macros._stitch_walk(driver, assume_top=True) is True
        assert state["taps"] == [(362, 417), (362, 517)]   # today only

    def test_no_today_header_on_screen_means_no_taps(
            self, tmp_path, monkeypatch):
        """A schedule scrolled past today (or filtered to another week)
        offers nothing this scan should touch."""
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        dates = "".join(
            f'<node class="android.widget.TextView" text="agosto {20+i}, 2026" '
            f'clickable="false" bounds="[9,{347+i*300}][98,{363+i*300}]"/>'
            for i in range(3))
        pages = {"collapsed": dates + self._card(401, "PACIENTE")}
        driver = self._driver({"page": "collapsed"}, pages)
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy") as tapped:
            macros._stitch_walk(driver, assume_top=True)
        tapped.assert_not_called()


class TestCanvasNeverWalked:
    """A swipe on a signature canvas is ink. The walk decision skips
    canvas screens, and the walk itself re-checks the screen in front at
    swipe time — the checklist's Salvar landed on the signature screen
    while a walk was already due, and the scroll gesture drew a straight
    line down the canvas she was about to sign (seen live, first field
    test)."""

    def test_the_walk_aborts_on_a_live_canvas(self):
        from unittest.mock import MagicMock
        driver = MagicMock()
        driver.page_source = ('<node resource-id="app:id/gestureSignature" '
                              'class="android.widget.FrameLayout" '
                              'bounds="[28,90][700,1560]"/>')
        assert macros._stitch_walk(driver) is False
        driver.swipe.assert_not_called()
        driver.execute_script.assert_not_called()

    def test_the_decision_skips_a_canvas_doc(self, tmp_path):
        import json as _json
        doc = {"id": "f1", "app": "com.hhaexchange.caregiver",
               "activity": "visitdetailactivity", "screen": "visit",
               "blocked": "", "full": False, "canvas": True,
               "statics": [], "elements": []}
        (tmp_path / "screen.json").write_text(_json.dumps(doc),
                                              encoding="utf-8")
        (tmp_path / "viewers.json").write_text(_json.dumps({"n": 1}),
                                               encoding="utf-8")
        runner = macros.Runner(tmp_path / "req.json",
                               tmp_path / "status.json",
                               screen_path=tmp_path / "screen.json",
                               viewers_path=tmp_path / "viewers.json")
        assert runner.maybe_stitch() is False


class TestMobileCaregiverExpiredSession:
    """The second lock, found by walking it live.

    The passcode only unlocks the app on this phone. When the SERVER session
    lapses the dashboard opens, says "Sesión caducada", and drops to a
    username-and-password form no number of keypad taps can answer — which is
    how an auth macro spins forever without signing anything in.
    """

    FORM = "com.tellus.evv.activities.LoginActivity"
    EXPIRED = ("<node text='Sesión caducada'/>"
               "<node text='Su sesión ha caducado, por favor vuelva a "
               "iniciar sesión.'/>")

    def _driver(self, activity, source=""):
        from unittest.mock import PropertyMock
        state = {"activity": activity}
        driver = MagicMock()
        type(driver).current_activity = PropertyMock(
            side_effect=lambda: state["activity"])
        type(driver).page_source = PropertyMock(side_effect=lambda: source)
        return driver, state

    def _run(self, driver, **secrets):
        import itertools

        from apt_log.secrets import MemorySecretProvider

        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=MemorySecretProvider(**secrets)), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["mobile_caregiver_pin"].run(driver, lambda _k: None)

    def test_a_form_still_drawing_is_waited_for_not_blamed(self):
        """THE ACTIVITY ARRIVES BEFORE ITS FIELDS DO.

        `on_login_screen` is satisfied by the activity's NAME, which Android
        reports the moment the activity starts — before its views are
        inflated. The password lookup asked once, a few milliseconds later,
        found nothing, and reported "the sign-in form is not where it was
        walked" — which reads like the app changed its ids.

        It had not. Every id was verified present and unchanged on the live
        phone at version 26.17. The misdiagnosis is the cost of the missing
        wait: the failure blamed the app and hid a plain race.
        """
        from apt_log.secrets import MC_PASSWORD

        driver, state = self._driver(self.FORM)
        typed, looks = [], {"n": 0}

        def find_elements(_by, selector):
            if "login_password_input" in selector:
                looks["n"] += 1
                if looks["n"] < 4:      # the activity is up; the views are not
                    return []
                box = MagicMock()
                box.send_keys.side_effect = lambda v: typed.append(v)
                return [box]
            if "login_button" in selector:
                button = MagicMock()

                def signed_in():
                    state["activity"] = "com.tellus.evv.activities.MainActivity"
                button.click.side_effect = signed_in
                return [button]
            return []
        driver.find_elements.side_effect = find_elements
        self._run(driver, **{MC_PASSWORD: "pw"})
        assert typed == ["pw"], "the form was blamed instead of waited for"

    def test_the_password_is_typed_into_the_form(self):
        from apt_log.secrets import MC_PASSWORD

        driver, state = self._driver(self.FORM)
        typed, boxes = [], {}

        def find_elements(by, selector):
            if "login_password_input" in selector:
                box = MagicMock()
                box.send_keys.side_effect = lambda v: typed.append(v)
                boxes["pw"] = box
                return [box]
            if "login_username_input" in selector:
                box = MagicMock()
                box.text = "SSequeira"          # remembered between sessions
                box.send_keys.side_effect = lambda v: typed.append(v)
                return [box]
            if "login_button" in selector:
                button = MagicMock()
                button.click.side_effect = lambda: state.update(
                    activity="com.tellus.evv.activities.DashboardActivity")
                return [button]
            return []

        driver.find_elements.side_effect = find_elements
        self._run(driver, **{MC_PASSWORD: "hunter2"})
        assert typed == ["hunter2"], "a remembered username is not retyped"

    def test_a_forgotten_username_is_filled_too(self):
        from apt_log.secrets import MC_PASSWORD, MC_USERNAME

        driver, state = self._driver(self.FORM)
        typed = []

        def find_elements(by, selector):
            if ("login_password_input" in selector
                    or "login_username_input" in selector):
                box = MagicMock()
                box.text = ""
                box.send_keys.side_effect = lambda v: typed.append(v)
                return [box]
            if "login_button" in selector:
                button = MagicMock()
                button.click.side_effect = lambda: state.update(
                    activity="com.tellus.evv.activities.DashboardActivity")
                return [button]
            return []

        driver.find_elements.side_effect = find_elements
        self._run(driver, **{MC_USERNAME: "SSequeira", MC_PASSWORD: "hunter2"})
        assert typed == ["SSequeira", "hunter2"]

    def test_without_a_password_nothing_is_typed_at_all(self):
        driver, _state = self._driver(self.FORM)
        driver.find_elements.side_effect = lambda *_a: []
        with pytest.raises(RuntimeError, match="none is stored"):
            self._run(driver)

    def test_only_the_expiry_dialog_is_dismissed(self):
        """Pressing whatever sits at android:id/button1 would press the
        positive button of any alert the app happened to be showing."""
        driver, _state = self._driver(
            "com.tellus.evv.activities.DashboardActivity",
            source="<node text='¿Borrar esta visita?'/>")
        clicked = []

        def find_elements(by, selector):
            if "button1" in selector:
                button = MagicMock()
                button.click.side_effect = lambda: clicked.append(1)
                return [button]
            return []

        driver.find_elements.side_effect = find_elements
        self._run(driver)
        assert clicked == [], "an unrecognised dialog stays untouched"

    def test_the_expiry_dialog_is_dismissed_to_reach_the_form(self):
        from apt_log.secrets import MC_PASSWORD

        driver, state = self._driver(
            "com.tellus.evv.activities.DashboardActivity",
            source=self.EXPIRED)
        clicked = []

        def find_elements(by, selector):
            if "button1" in selector:
                button = MagicMock()

                def click():
                    clicked.append(1)
                    state["activity"] = self.FORM
                button.click.side_effect = click
                return [button]
            if ("login_password_input" in selector
                    or "login_username_input" in selector):
                box = MagicMock()
                box.text = "SSequeira"
                return [box]
            if "login_button" in selector:
                button = MagicMock()
                button.click.side_effect = lambda: state.update(
                    activity="com.tellus.evv.activities.DashboardActivity")
                return [button]
            return []

        driver.find_elements.side_effect = find_elements
        self._run(driver, **{MC_PASSWORD: "hunter2"})
        assert clicked == [1]


    def test_the_form_is_found_under_a_foreign_id_namespace(self):
        """The live failure: UiAutomator2 prefixes a bare id with the app's
        package, and this app's package is not the namespace its ids live
        in — application com.tellus.evv.v2, resources com.tellus.evv. Every
        bare-id lookup came back empty on a form that was plainly there."""
        from apt_log.secrets import MC_PASSWORD

        driver, state = self._driver(self.FORM)
        typed = []
        # Only ids under the FOREIGN namespace exist here. A locator that
        # assumes the application package finds nothing.
        tree = {"com.tellus.evv:id/login_username_input": "SSequeira",
                "com.tellus.evv:id/login_password_input": "",
                "com.tellus.evv:id/login_button": None}

        def find_elements(by, selector):
            if by != "xpath":
                return []
            found = []
            for rid, text in tree.items():
                needle = selector.split('":id/')[-1].split('"')[0] \
                    if '":id/' in selector else None
                if needle and rid.endswith(":id/" + needle):
                    box = MagicMock()
                    box.text = text
                    box.send_keys.side_effect = lambda v: typed.append(v)
                    box.click.side_effect = lambda: state.update(
                        activity="com.tellus.evv.activities.DashboardActivity")
                    found.append(box)
            return found

        driver.find_elements.side_effect = find_elements
        self._run(driver, **{MC_PASSWORD: "hunter2"})
        assert typed == ["hunter2"]

    def test_the_sign_in_button_does_not_catch_its_neighbours(self):
        """login_passwordhelp_button and login_forgotusername_button sit
        beside it; anchoring on ":id/" keeps the match to a whole segment."""
        from apt_log import macros as m
        for rid in ("com.tellus.evv:id/login_passwordhelp_button",
                    "com.tellus.evv:id/login_forgotusername_button"):
            assert ':id/login_button' not in rid
        assert ':id/login_button' in "com.tellus.evv:id/login_button"
        assert ':id/login_button"' in m._MC_SIGN_IN

    def test_the_macro_is_offered_on_a_password_alone(self):
        """The app locks two ways; either secret makes it worth offering."""
        from apt_log.secrets import MC_PASSWORD, MC_PIN, MemorySecretProvider

        only_password = MemorySecretProvider(**{MC_PASSWORD: "hunter2"})
        only_pin = MemorySecretProvider(**{MC_PIN: "2580"})
        neither = MemorySecretProvider()
        for provider, expected in ((only_password, "mobile_caregiver_pin"),
                                   (only_pin, "mobile_caregiver_pin"),
                                   (neither, None)):
            assert macros.auth_macro_for(
                "com.tellus.evv.v2", provider) == expected


class TestThePasscodeGateBehindTheSignIn:
    """The lock that comes up AFTER the password, found on the live phone.

    Leaving LoginActivity was this macro's whole test of success, and the app
    answers a fresh server sign-in by raising its passcode screen a second
    later. The Pi's log, to the second: signed in 12:46:57, DashboardActivity
    12:47:00, PinActivity 12:47:01 — and `macro mobile_caregiver_pin
    finished` at :57, before the gate existed. The app then sat locked for
    half an hour while the portal called it done, and the owner found it by
    opening the app himself and asking what the screen was.
    """

    FORM = "com.tellus.evv.activities.LoginActivity"
    GATE = "com.tellus.evv.activities.PinActivity"
    HOME = "com.tellus.evv.activities.DashboardActivity"
    PIN = "2580"
    # Six clears (the code's length plus two) and then the four digits.
    TAPS_TO_UNLOCK = len(PIN) + 2 + len(PIN)

    def _driver(self, unlocks=True):
        """A phone that signs in and lands on the passcode gate."""
        from unittest.mock import PropertyMock

        keypad = TestMobileCaregiverPin()._keypad()
        state = {"activity": self.FORM, "taps": 0, "unlocks": unlocks}
        driver = MagicMock()
        type(driver).current_activity = PropertyMock(
            side_effect=lambda: state["activity"])
        # The form carries no keypad and the gate carries nothing else, so
        # neither path can be satisfied by the other's markup.
        type(driver).page_source = PropertyMock(
            side_effect=lambda: (keypad if state["activity"] == self.GATE
                                 else "<hierarchy></hierarchy>"))

        def find_elements(_by, selector):
            if state["activity"] != self.FORM:
                return []
            if "login_password_input" in selector:
                box = MagicMock()
                box.text = ""
                return [box]
            if "login_username_input" in selector:
                box = MagicMock()
                box.text = "remembered between sessions"
                return [box]
            if "login_button" in selector:
                button = MagicMock()
                # What the phone actually did: past the dashboard and onto
                # the gate, faster than anything could look.
                button.click.side_effect = lambda: state.update(
                    activity=self.GATE)
                return [button]
            return []

        driver.find_elements.side_effect = find_elements
        return driver, state

    def _run(self, driver, state):
        import itertools

        from apt_log.secrets import (MC_PASSWORD, MC_PIN, MemorySecretProvider)

        taps: list = []
        original = macros._mc_tap

        def tap(bounds, _o=original):
            state["taps"] += 1
            _o(bounds)
            if state["unlocks"] and state["taps"] >= self.TAPS_TO_UNLOCK:
                state["activity"] = self.HOME

        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.macros._tap_xy",
                   side_effect=lambda x, y: taps.append((x, y))), \
             patch.object(macros, "_mc_tap", side_effect=tap), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=MemorySecretProvider(
                       **{MC_PASSWORD: "hunter2", MC_PIN: self.PIN})), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["mobile_caregiver_pin"].run(driver, lambda _k: None)
        return taps

    def test_the_gate_raised_behind_the_password_is_answered(self):
        driver, state = self._driver()
        self._run(driver, state)
        assert state["activity"] == self.HOME, (
            "the macro finished onto the passcode screen, which is exactly "
            "how the app sat locked for half an hour")

    def test_the_code_is_typed_on_the_right_keys(self):
        """Not merely "some taps happened" — the passcode itself."""
        driver, state = self._driver()
        taps = self._run(driver, state)

        def centre(d):
            i = "1234567890".index(d)
            x = 299 + (i % 3) * 44
            y = 784 + (i // 3) * 44
            keys = TestMobileCaregiverPin()
            return (x + keys.KEY_W // 2, y + keys.KEY_H // 2)

        assert taps[-4:] == [centre(d) for d in self.PIN]

    def test_a_gate_that_does_not_open_is_a_failure_not_a_finish(self):
        """The whole point. "Done" onto a locked door is the one answer this
        macro must not give — a person can only act on being told."""
        driver, state = self._driver(unlocks=False)
        with pytest.raises(RuntimeError, match="passcode screen"):
            self._run(driver, state)

    def test_the_passcode_is_never_typed_twice_in_one_run(self):
        """It locks after a few wrong ones. If the first attempt did not
        take, the macro raises — it does not come round for another."""
        driver, state = self._driver(unlocks=False)
        with pytest.raises(RuntimeError):
            self._run(driver, state)
        assert state["taps"] == self.TAPS_TO_UNLOCK, (
            "the code went in more than once")


class TestClearScreen:
    """The hand-operated way out from under a system panel.

    Written because the automatic one could not do the job and there was
    nothing for a person to press: the shade sat over inMyTeam for twenty
    minutes, the collapse command reported success every time, and the portal
    went on rendering the app underneath as though it were in front.
    """

    def _run(self, focus_seq, front_seq, last_care="com.inmyteam.inmyteam",
             floating=None):
        from apt_log import feed as feed_mod

        calls = []
        collapsed = []
        focus = list(focus_seq)
        front = list(front_seq)

        def fake_adb(args, serial=None, **kw):
            calls.append(args)
            return type("R", (), {"stdout": b"", "returncode": 0})()

        with patch.object(feed_mod, "collapse_shade",
                          side_effect=lambda *a, **k: collapsed.append(1)), \
             patch.object(feed_mod, "current_focus",
                          side_effect=lambda *a, **k: focus.pop(0)
                          if focus else ""), \
             patch.object(feed_mod, "_adb", side_effect=fake_adb), \
             patch.object(feed_mod, "last_care_app", return_value=last_care), \
             patch.object(feed_mod, "pinned_window",
                          return_value=dict(floating or {})), \
             patch.object(macros, "_front_package",
                          side_effect=lambda *a, **k: front.pop(0)
                          if len(front) > 1 else (front[0] if front else "")), \
             patch.object(macros, "wait_for", return_value=True), \
             patch.object(macros.time, "sleep"):
            macros._clear_screen(MagicMock(), lambda step: None)
        return calls, collapsed

    def test_the_shade_is_collapsed_first(self):
        calls, collapsed = self._run(
            ["com.inmyteam.inmyteam/.Main"], ["com.inmyteam.inmyteam"])
        assert collapsed, "the swipe that actually works must be tried"

    def test_a_panel_the_swipe_cannot_reach_gets_a_back(self):
        """The volume dialog is the other one she can raise by accident, and
        a shade swipe does nothing to it."""
        calls, _ = self._run(["VolumeDialog"], ["com.inmyteam.inmyteam"])
        assert ["shell", "input", "keyevent", "KEYCODE_BACK"] in calls

    def test_back_is_never_spent_on_the_app_itself(self):
        """A Back into a care app is a navigation she did not ask for — and
        mid-visit it is a step backwards out of a form."""
        calls, _ = self._run(["com.inmyteam.inmyteam/.Main"],
                             ["com.inmyteam.inmyteam"])
        assert not [c for c in calls if "keyevent" in c]

    def test_the_care_app_is_brought_back(self):
        calls, _ = self._run(["com.inmyteam.inmyteam/.Main"],
                             ["com.android.settings"])
        launches = [c for c in calls if "monkey" in c]
        assert launches and "com.inmyteam.inmyteam" in launches[0]

    def test_an_app_already_in_front_is_not_relaunched(self):
        """Gentle is the whole promise: relaunching inMyTeam mid-visit to fix
        a shade would cost more than the shade did."""
        calls, _ = self._run(["com.inmyteam.inmyteam/.Main"],
                             ["com.inmyteam.inmyteam"])
        assert not [c for c in calls if "monkey" in c]

    def test_nothing_is_force_stopped(self):
        calls, _ = self._run(["VolumeDialog"], ["com.android.settings"])
        assert not [c for c in calls if "force-stop" in c]
        assert not [c for c in calls if "am" in c]

    def test_no_care_app_seen_means_no_guess(self):
        """Never launch a package the watchdog has not actually watched."""
        calls, _ = self._run(["com.android.settings/.Settings"],
                             ["com.android.settings"], last_care="")
        assert not [c for c in calls if "monkey" in c]

    # A FLOATING WINDOW is the other thing that can be over the app, and it
    # answers none of the above: it is another app's task pinned on top,
    # so a shade swipe misses it, a Back goes to the app underneath, and
    # bringing the care app to the front leaves it exactly where it was.
    # Reported on 10 September as "a mini map getting in the way of starting
    # a visit" — Maps navigation, opened from the address link on the visit,
    # pinned over "Comenzar Visita".
    def test_the_app_floating_over_this_one_is_stopped(self):
        calls, _ = self._run(
            ["com.tellus.evv.v2/.Dashboard"], ["com.tellus.evv.v2"],
            last_care="com.tellus.evv.v2",
            floating={"app": "com.google.android.apps.maps",
                      "b": [480, 1300, 920, 1880]})
        stops = [c for c in calls if "force-stop" in c]
        assert stops and stops[0][-1] == "com.google.android.apps.maps"

    def test_the_floating_app_also_loses_the_permission(self):
        """Pressing the button must not be a weaker act than not pressing
        it: the watchdog takes the app-op by itself within a tick, so the
        hand-operated version does too. Otherwise the same map is back over
        the same button the next time she taps an address."""
        calls, _ = self._run(
            ["com.tellus.evv.v2/.Dashboard"], ["com.tellus.evv.v2"],
            last_care="com.tellus.evv.v2",
            floating={"app": "com.google.android.apps.maps",
                      "b": [480, 1300, 920, 1880]})
        assert ["shell", "appops", "set", "com.google.android.apps.maps",
                "PICTURE_IN_PICTURE", "ignore"] in calls

    def test_a_care_app_loses_the_permission_but_keeps_its_screen(self):
        calls, _ = self._run(
            ["com.tellus.evv.v2/.Dashboard"], ["com.tellus.evv.v2"],
            last_care="com.tellus.evv.v2",
            floating={"app": "com.tellus.evv.v2", "b": [0, 0, 100, 100]})
        assert ["shell", "appops", "set", "com.tellus.evv.v2",
                "PICTURE_IN_PICTURE", "ignore"] in calls
        assert not [c for c in calls if "force-stop" in c]

    def test_a_care_app_is_never_the_one_stopped(self):
        """Whatever the dump says. Force-stopping one of the four to clear a
        corner would throw away the screen she is working on — and those four
        are exactly what this button exists to return her to."""
        calls, _ = self._run(
            ["com.tellus.evv.v2/.Dashboard"], ["com.tellus.evv.v2"],
            last_care="com.tellus.evv.v2",
            floating={"app": "com.tellus.evv.v2", "b": [0, 0, 100, 100]})
        assert not [c for c in calls if "force-stop" in c]

    def test_nothing_floating_means_nothing_stopped(self):
        calls, _ = self._run(["com.inmyteam.inmyteam/.Main"],
                             ["com.inmyteam.inmyteam"])
        assert not [c for c in calls if "force-stop" in c]

    def test_it_is_offered_as_an_operation(self):
        assert "clear_screen" in macros.OPERATIONS
        assert "clear_screen" in macros.MACROS

    def test_it_asks_for_no_confirmation(self):
        """Restarting the phone does; dismissing a panel does not. A
        confirmation on the one button that unsticks the screen is a second
        thing to get past while stuck."""
        assert "clear_screen" not in macros.CONFIRM


class TestCheckStarredTasks:
    """Ticking the plan of care's required tasks.

    "if there is a star next to a task we must check mark it" — thirteen
    boxes of 32px, driven from another state, before every check-out.

    Bounds below are the live ones off inMyTeam's check-out page at 720x1600.
    Two CheckBox columns, identical in class, size, id (none) and caption
    (none): the task's own tick at x=24, and "Patient refused" at x=591.
    Position is the only thing that tells them apart, which is why it is the
    rule — and why the wrong one is a test rather than a comment.
    """

    W, H = 720, 1600

    def _page(self, checked=(), refused_checked=()):
        rows = []
        for i in range(13):
            top = 307 + i * 42
            rows.append(
                f'<node class="android.widget.CheckBox" resource-id=""'
                f' bounds="[24,{top}][56,{top + 32}]" enabled="true"'
                f' clickable="true"'
                f' checked="{"true" if i in checked else "false"}" />')
            rows.append(
                f'<node class="android.widget.CheckBox" resource-id=""'
                f' bounds="[591,{top + 17}][623,{top + 49}]" enabled="true"'
                f' clickable="true"'
                f' checked="{"true" if i in refused_checked else "false"}" />')
            rows.append(
                f'<node class="android.widget.TextView" text="*"'
                f' bounds="[16,{top + 9}][24,{top + 25}]" />')
        # The instruction sentence and both signature captions carry a star
        # too, and none of them is a task.
        rows.append('<node class="android.widget.TextView" text="*"'
                    ' bounds="[16,261][24,277]" />')
        rows.append('<node class="android.widget.TextView" text="*"'
                    ' bounds="[16,1007][24,1023]" />')
        rows.append('<node class="android.widget.TextView" text="*"'
                    ' bounds="[16,1132][24,1148]" />')
        return "<hierarchy>" + "".join(rows) + "</hierarchy>"

    def _driver(self, xml):
        driver = MagicMock()
        driver.page_source = xml
        driver.get_window_size.return_value = {"width": self.W,
                                               "height": self.H}
        return driver

    def test_every_starred_task_is_found(self):
        found = macros._starred_tasks(self._driver(self._page()))
        assert len(found) == 13

    def test_the_refused_column_is_never_one_of_them(self):
        """Ticking it says the opposite of what this macro is for."""
        found = macros._starred_tasks(self._driver(self._page()))
        assert all(t["b"][0] < self.W * 0.25 for t in found)
        assert not [t for t in found if t["b"][0] == 591]

    def test_a_star_with_no_tick_on_its_line_is_not_a_task(self):
        """The instruction sentence and the two signature captions each carry
        one. Matching them would be the macro wandering off the task list."""
        found = macros._starred_tasks(self._driver(self._page()))
        for stray in (261, 1007, 1132):
            assert not [t for t in found
                        if t["b"][1] <= stray + 8 <= t["b"][3]]

    def test_already_ticked_tasks_are_left_alone(self):
        """A tap TOGGLES. Running this over a half-filled list would undo the
        caregiver's own work."""
        found = macros._starred_tasks(
            self._driver(self._page(checked=(0, 3, 7))))
        assert len(found) == 10

    def test_a_fully_ticked_page_asks_for_nothing(self):
        found = macros._starred_tasks(
            self._driver(self._page(checked=tuple(range(13)))))
        assert found == []

    def test_a_refused_task_is_still_offered(self):
        """Refusing is a different statement from doing, and the star still
        stands. Whether the two may both be on is the app's business."""
        found = macros._starred_tasks(
            self._driver(self._page(refused_checked=(2,))))
        assert len(found) == 13

    def test_nothing_happens_without_a_screen_size(self):
        driver = self._driver(self._page())
        driver.get_window_size.return_value = {}
        assert macros._starred_tasks(driver) == []

    def test_it_taps_each_pending_box_once(self):
        driver = self._driver(self._page())
        taps = []
        with patch.object(macros, "_tap_xy",
                          side_effect=lambda x, y: taps.append((x, y))), \
             patch.object(macros.time, "sleep"), \
             patch.object(macros, "_pending_tasks",
                          side_effect=[macros._starred_tasks(driver), []]):
            macros._check_tasks(driver, lambda step: None)
        assert len(taps) == 13
        assert all(x < self.W * 0.25 for x, _ in taps)

    def test_a_box_that_did_not_take_is_named(self):
        """A plan of care submitted a tick short is rejected by the agency,
        and she finds out hours later."""
        driver = self._driver(self._page())
        pending = macros._starred_tasks(driver)
        with patch.object(macros, "_tap_xy"), \
             patch.object(macros.time, "sleep"), \
             patch.object(macros, "_pending_tasks",
                          side_effect=[pending, pending[:2]]):
            with pytest.raises(RuntimeError, match="did not tick"):
                macros._check_tasks(driver, lambda step: None)

    def test_it_is_registered_with_a_name_in_both_languages(self):
        import json
        from pathlib import Path

        assert "check_tasks" in macros.MACROS
        base = Path(__file__).resolve().parents[1] / "src/apt_log/ui/locales"
        for name in ("en.json", "es.json"):
            words = json.loads((base / name).read_text(encoding="utf-8"))
            for key in ("macro.check_tasks", "macro.step.ticking",
                        "macro.step.nothing_to_check"):
                assert words.get(key), f"{name} is missing {key}"

    def test_the_ticking_label_is_not_shown_for_anything_else(self):
        """ONE KEY WAS DOING TWO JOBS, and the rarer one had the label.

        `macro.step.checking` is reported by ten places — both sign-in walks,
        the legacy login, opening an app, going to an app's home — and in all
        of them it means "verifying what I just did worked". Only this macro
        meant ticking. The label was written for this macro, so opening an app
        told her it was "ticking the required tasks", which is what it was
        reported as: a weird loading state on app open.

        So the tasks step has its own key, and the generic one says the
        generic thing. This guards the split rather than the wording: if some
        future step reports `checking` again, that is fine; if the tasks
        macro goes back to sharing it, this fails.
        """
        import ast
        import inspect
        import json
        import textwrap
        from pathlib import Path

        body = textwrap.dedent(inspect.getsource(macros._check_tasks))
        reported = {n.args[0].value
                    for n in ast.walk(ast.parse(body))
                    if isinstance(n, ast.Call)
                    and getattr(n.func, "id", "") == "report"
                    and n.args and isinstance(n.args[0], ast.Constant)}
        assert "macro.step.ticking" in reported
        assert "macro.step.checking" not in reported, (
            "the tasks macro is sharing the generic verifying step again")

        base = Path(__file__).resolve().parents[1] / "src/apt_log/ui/locales"
        for name in ("en.json", "es.json"):
            words = json.loads((base / name).read_text(encoding="utf-8"))
            assert words["macro.step.checking"] != words["macro.step.ticking"]

    def test_it_only_ever_taps_and_reads(self):
        """The tedious half is what this automates. Every consequential
        decision on the page stays hers — so the body presses nothing but the
        boxes it found, and reaches for no other control."""
        import ast
        import inspect
        import textwrap

        tree = ast.parse(textwrap.dedent(inspect.getsource(macros._check_tasks)))
        called = {n.func.id for n in ast.walk(tree)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        assert called <= {"_pending_tasks", "_tap_xy", "report", "len",
                          "RuntimeError"}, f"unexpected calls: {called}"


class TestCheckingHHAeXchangePlusTasks:
    """The same button, on the other app's plan of care.

    HHAeXchange+ writes this page nothing like inMyTeam does. Every task
    carries a named pair of its own — `poc_task_item_status_completed_false`
    beside `poc_task_item_status_refused_false` — and neither is marked
    clickable: the app declares them in a screen reader's sentence instead
    ("no seleccionado  Se realizó  %1$s  Toca dos veces para activar").

    Bounds and ids below are the live ones off the Funciones page at 720x1600,
    recorded with the caregiver standing in the patient's home.
    """

    W, H = 720, 1600

    def _page(self, done=(), refused=(), count=14):
        def tick(kind, i, on, top):
            state = "true" if on else "false"
            word = "seleccionado" if on else "no seleccionado"
            caption = "Se realizó" if kind == "completed" else "No realizado"
            left = 636 if kind == "completed" else 667
            return (f'<node class="android.view.View"'
                    f' resource-id="poc_task_item_status_{kind}_{state}"'
                    f' clickable="false" text=""'
                    f' content-desc="{word} {caption} %1$s Toca dos veces'
                    f' para activar"'
                    f' bounds="[{left},{top}][{left + 31},{top + 29}]"'
                    f' package="com.hhaexchange.uma" />')

        rows = []
        for i in range(count):
            top = 150 + i * 51
            rows.append(f'<node class="android.widget.TextView"'
                        f' text="Tarea {i}" bounds="[37,{top}][110,{top+10}]"'
                        f' package="com.hhaexchange.uma" />')
            rows.append(tick("completed", i, i in done, top))
            rows.append(tick("refused", i, i in refused, top))
        rows.append('<node class="android.view.View" clickable="true"'
                    ' resource-id="poc_task_save_button" text=""'
                    ' content-desc="Salvar" bounds="[11,1500][709,1525]"'
                    ' package="com.hhaexchange.uma" />')
        return "<hierarchy>" + "".join(rows) + "</hierarchy>"

    def _driver(self, xml):
        driver = MagicMock()
        driver.page_source = xml
        driver.get_window_size.return_value = {"width": self.W,
                                               "height": self.H}
        return driver

    def test_every_task_is_found(self):
        assert len(macros._poc_tasks(self._driver(self._page()))) == 14

    def test_the_refused_column_is_never_one_of_them(self):
        """Saying "the patient refused this" on her behalf is not a thing
        this macro will ever do. Nothing named `refused` is even looked at."""
        found = macros._poc_tasks(self._driver(self._page()))
        assert all(POC in t["rid"] for t in found
                   for POC in [macros.POC_DONE_ID])
        assert not [t for t in found if "refused" in t["rid"]]

    def test_a_task_already_done_is_left_alone(self):
        """A tap TOGGLES — this would take her tick back off."""
        found = macros._poc_tasks(self._driver(self._page(done=(0, 3, 7))))
        assert len(found) == 11

    def test_a_fully_ticked_page_asks_for_nothing(self):
        assert macros._poc_tasks(
            self._driver(self._page(done=tuple(range(14))))) == []

    def test_a_refused_task_is_still_offered(self):
        """Refusing is a different statement from doing; whether both may be
        on is the app's business, not this macro's."""
        assert len(macros._poc_tasks(
            self._driver(self._page(refused=(2,))))) == 14

    def test_both_readings_have_to_agree_before_anything_is_pressed(self):
        """The id's last word and the state written into the description come
        from different places and are parsed by different code. If they ever
        disagree the task is left alone and she decides — because a wrong
        read here does not merely fail to help, it takes a tick BACK OFF."""
        xml = self._page().replace(
            'resource-id="poc_task_item_status_completed_false"'
            ' clickable="false" text=""'
            ' content-desc="no seleccionado Se realizó %1$s Toca dos veces'
            ' para activar" bounds="[636,150][667,179]"',
            'resource-id="poc_task_item_status_completed_true"'
            ' clickable="false" text=""'
            ' content-desc="no seleccionado Se realizó %1$s Toca dos veces'
            ' para activar" bounds="[636,150][667,179]"', 1)
        assert len(macros._poc_tasks(self._driver(xml))) == 13

    def test_the_save_button_is_not_a_task(self):
        found = macros._poc_tasks(self._driver(self._page()))
        assert not [t for t in found if "save" in t["rid"]]

    # ------------------------------------------------------- one button, two
    def test_the_app_in_front_decides_which_reading(self):
        driver = self._driver(self._page())
        with patch.object(macros, "_front_package",
                          return_value="com.hhaexchange.uma"):
            assert len(macros._pending_tasks(driver)) == 14
        with patch.object(macros, "_front_package",
                          return_value="com.inmyteam.inmyteam"):
            # inMyTeam's reading finds no stars on this page, and says so
            # rather than pressing anything it half-recognises.
            assert macros._pending_tasks(driver) == []

    def test_it_taps_each_pending_pair_once_on_the_done_side(self):
        driver = self._driver(self._page())
        taps = []
        with patch.object(macros, "_tap_xy",
                          side_effect=lambda x, y: taps.append((x, y))), \
             patch.object(macros.time, "sleep"), \
             patch.object(macros, "_pending_tasks",
                          side_effect=[macros._poc_tasks(driver), []]):
            macros._check_tasks(driver, lambda step: None)
        assert len(taps) == 14
        # 636..667 is Se realizó; 667..698 is No realizado.
        assert all(636 <= x <= 667 for x, _ in taps)

    def test_a_tick_that_did_not_take_is_named(self):
        driver = self._driver(self._page())
        pending = macros._poc_tasks(driver)
        with patch.object(macros, "_tap_xy"), \
             patch.object(macros.time, "sleep"), \
             patch.object(macros, "_pending_tasks",
                          side_effect=[pending, pending[:3]]):
            with pytest.raises(RuntimeError, match="did not tick"):
                macros._check_tasks(driver, lambda step: None)

    def test_it_still_only_taps_and_reads(self):
        import ast
        import inspect
        import textwrap

        tree = ast.parse(textwrap.dedent(inspect.getsource(macros._poc_tasks)))
        called = {n.func.id for n in ast.walk(tree)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        assert not called & {"_tap_xy", "_press", "_swipe"}


class TestSomeoneIsWatching:
    """"Instead of an auth trigger we were stranded on the signin page so I
    had to leave and click on the app for her to trigger an auth."

    Auto sign-in is gated on somebody being on the portal, and rightly: an
    unwatched phone loops sign-in against its own inactivity timer all night,
    which is what the gate was built after.

    But the count is LIVE SOCKETS, and a phone's browser drops its socket for
    every ordinary reason — the screen locks, she switches to the camera, iOS
    suspends the tab. Read strictly that is "nobody is watching", so the
    app's fifteen-minute timer signed the session out mid-visit and the one
    thing that exists to fix that refused to run.
    """

    def _write(self, tmp_path, payload, age=0.0):
        import os

        target = tmp_path / "viewers.json"
        target.write_text(json.dumps(payload), encoding="utf-8")
        if age:
            when = time.time() - age
            os.utime(target, (when, when))
        return target

    def test_somebody_on_a_socket_counts(self, tmp_path):
        assert macros.someone_is_watching(
            self._write(tmp_path, {"n": 1, "seen": time.time()}))

    def test_nobody_ever_does_not(self, tmp_path):
        assert not macros.someone_is_watching(
            self._write(tmp_path, {"n": 0, "seen": 0}))

    def test_a_browser_that_backgrounded_still_counts(self, tmp_path):
        """The socket is gone; she is still standing in the kitchen."""
        assert macros.someone_is_watching(
            self._write(tmp_path, {"n": 0, "seen": time.time() - 120}))

    def test_but_not_hours_later(self, tmp_path):
        """Three in the morning, which is the case the gate exists for."""
        assert not macros.someone_is_watching(
            self._write(tmp_path, {"n": 0, "seen": time.time() - 6 * 3600}))

    def test_the_window_outlasts_the_apps_own_timeout(self, tmp_path):
        """HHAeXchange+ signs out after fifteen minutes idle. A window
        shorter than that would close before the thing it is waiting for."""
        assert macros.ATTENDED_WINDOW > 15 * 60

    def test_a_stale_file_cannot_claim_a_live_socket(self, tmp_path):
        """The mtime is the liveness half: a crashed UI must read as nobody
        watching, not as somebody."""
        assert not macros.someone_is_watching(
            self._write(tmp_path, {"n": 3, "seen": 0}, age=600))

    def test_a_stale_file_can_still_carry_its_stamp(self, tmp_path):
        """The stamp carries its own age, so it does not need the mtime —
        and a UI that died two minutes ago was watched two minutes ago."""
        assert macros.someone_is_watching(
            self._write(tmp_path, {"n": 3, "seen": time.time() - 120},
                        age=600))

    def test_a_stamp_from_the_future_is_not_trusted(self, tmp_path):
        assert not macros.someone_is_watching(
            self._write(tmp_path, {"n": 0, "seen": time.time() + 9999}))

    def test_nonsense_is_refused_rather_than_guessed(self, tmp_path):
        for payload in ({"n": "x"}, {"seen": "soon"}, {}, []):
            assert not macros.someone_is_watching(
                self._write(tmp_path, payload))

    def test_a_missing_file_is_nobody(self, tmp_path):
        assert not macros.someone_is_watching(tmp_path / "nope.json")


class TestTheUpdateWall:
    """Found on the live phone while looking at this macro: Mobile
    Caregiver+ sitting on its dashboard behind a dialog with one button —
    "Actualizar ahora", "Existe una nueva versión disponible en la Play
    Store".

    Not a passcode, not an expired session, nothing the auth macro was
    written to answer, and nothing it could see. It looked for a keypad,
    found none; looked for the expiry wording, found none; waited six seconds
    for a sign-in form that was never coming, and reported DONE over an app
    that could not be used.

    A macro reporting success over a wall is worse than one that fails,
    because the next thing anybody does is trust it.
    """

    WALL = {"app": "com.tellus.evv.v2",
            "statics": [{"txt": "Actualizar ahora"},
                        {"txt": "Existe una nueva versión disponible en la "
                                "Play Store"}],
            "elements": [{"txt": "Actualizar ahora"}]}

    def test_the_wall_is_recognised(self):
        assert macros.update_wall_on_screen(self.WALL)

    def test_the_english_wording_too(self):
        assert macros.update_wall_on_screen({
            "app": "com.tellus.evv.v2",
            "statics": [{"txt": "A new version is available"}],
            "elements": []})

    def test_an_ordinary_dashboard_is_not_a_wall(self):
        assert not macros.update_wall_on_screen({
            "app": "com.tellus.evv.v2",
            "statics": [{"txt": "Mis visitas"}], "elements": []})

    def test_another_apps_words_do_not_count(self):
        """Per app, like every other wording table here."""
        assert not macros.update_wall_on_screen({
            "app": "com.inmyteam.inmyteam",
            "statics": [{"txt": "Actualizar ahora"}], "elements": []})

    def test_a_doc_of_nothing_is_not_a_wall(self):
        assert not macros.update_wall_on_screen(None)
        assert not macros.update_wall_on_screen({})

    def test_the_button_is_never_pressed(self):
        """It leads to the Play Store, and installing a new version of an app
        this project reads by resource-id changes every assumption in that
        file. That is a decision for a person on a morning when somebody can
        check afterwards."""
        import ast
        import inspect
        import textwrap

        tree = ast.parse(textwrap.dedent(
            inspect.getsource(macros._mobile_caregiver_pin)))
        strings = {n.value for n in ast.walk(tree)
                   if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert not any("actualizar" in s.lower() and "//" in s
                       for s in strings)

    def test_the_macro_says_so_instead_of_claiming_success(self):
        """The whole point: what it used to do here was return quietly."""
        import inspect

        body = inspect.getsource(macros._mobile_caregiver_pin)
        assert "macro.step.update_required" in body
        assert "blocked behind its own update prompt" in body

    def test_it_says_so_in_both_languages(self):
        import json as json_mod
        from pathlib import Path

        base = Path(__file__).resolve().parents[1] / "src/apt_log/ui/locales"
        for name in ("en.json", "es.json"):
            words = json_mod.loads((base / name).read_text(encoding="utf-8"))
            assert words.get("macro.step.update_required")


class TestAnsweringTheUpdateWall:
    """The other half of the wall: a way for a PERSON to say yes.

    Refusing to press it automatically was right and stays right — an
    install replaces the software every rule in macros.py was written
    against. But refusing automatically is not the same as having no way at
    all, and Mobile Caregiver+ proved the difference by raising its wall on
    a phone that then could not record anything: the app's own button opens
    the Play Store, where the containment watchdog bounces her back within
    five seconds. From the portal that is a loop with no way out.
    """

    MC = "com.tellus.evv.v2"

    # The real listing, off the phone. The button is a clickable View with NO
    # text; the word lives in a child that is not clickable; and "Last updated
    # Aug 10, 2026" sits a few rows below it, which is what makes a substring
    # match the wrong tool.
    PAGE = [
        ("", True, (831, 93, 306, 25)),        # the Update button itself
        ("Update", False, (972, 100, 24, 11)),  # ...and its loose label
        ("", True, (520, 93, 305, 25)),        # Uninstall's button
        ("Uninstall", False, (658, 100, 30, 11)),
        ("Last updated Aug 10, 2026", False, (520, 145, 79, 9)),
        ("Mobile Caregiver+", False, (571, 49, 104, 17)),
        ("", True, (0, 0, 1600, 720)),         # the page, which encloses all
    ]

    def _node(self, text, clickable, box):
        from unittest.mock import MagicMock

        node = MagicMock()
        node.text = text
        node.get_attribute.return_value = ""
        node.rect = {"x": box[0], "y": box[1],
                     "width": box[2], "height": box[3]}
        node._clickable = clickable
        return node

    def _driver(self, page=None):
        from unittest.mock import MagicMock

        rows = [self._node(*row) for row in (page or self.PAGE)]

        def find(_how, xpath):
            if "@clickable" in xpath:
                return [n for n in rows if n._clickable]
            return [n for n in rows if n.text]

        driver = MagicMock()
        driver.find_elements.side_effect = find
        return driver, rows

    def _run(self, driver, versions_seq, steps=None):
        """Run the macro against a scripted phone.

        The phone reports the Play Store in front until the macro sends the
        launcher intent that brings the care app back — which is what really
        happens, and what keeps `_back_to` from waiting out its timeout in
        every one of these tests. `versions_seq` is what `dumpsys` answers,
        read in order, so an install can be made to land on any poll.
        """
        from unittest.mock import patch as patch_mod

        seen = list(versions_seq)
        calls = {"adb": [], "forgot": []}

        def front_package():
            came_back = any("monkey" in a for a in calls["adb"])
            return self.MC if came_back else "com.android.vending"

        def version_of(package, serial=None):
            return seen.pop(0) if len(seen) > 1 else seen[0]
        with patch_mod.object(macros, "_front_package", front_package), \
                patch_mod.object(macros, "_last_care_package",
                                 lambda: self.MC), \
                patch_mod.object(macros, "wake_display", lambda: None), \
                patch_mod.object(macros, "_forget_stitched",
                                 calls["forgot"].append), \
                patch_mod("apt_log.feed._adb",
                          lambda args, *a, **k: calls["adb"].append(args)), \
                patch_mod("apt_log.versions.of", version_of), \
                patch_mod("apt_log.versions.check", lambda **k: []), \
                patch_mod.object(macros, "STORE_POLL", 0.0), \
                patch_mod.object(macros, "STORE_BUTTON_WAIT", 0.0), \
                patch_mod.object(macros, "STORE_INSTALL_TIMEOUT", 0.6):
            macros.MACROS["update_app"].run(
                driver, (steps if steps is not None else []).append)
        return calls

    def test_it_opens_the_store_on_the_app_it_was_pointed_at(self):
        driver, _ = self._driver()
        calls = self._run(driver, [{"code": "979"}, {"code": "980"}])
        opened = [" ".join(a) for a in calls["adb"]]
        assert any(f"market://details?id={self.MC}" in line for line in opened)

    def test_it_presses_the_button_the_word_sits_inside(self):
        """The label and the button are different nodes: on the real listing
        the clickable View carries no text at all. The centre asserted here
        is the BUTTON's — [831,93] plus 306x25 — not the word's."""
        driver, _ = self._driver()
        self._run(driver, [{"code": "979"}, {"code": "980"}])
        driver.tap.assert_called_once()
        (point,), = driver.tap.call_args.args,
        assert point == [(831 + 306 // 2, 93 + 25 // 2)]

    def test_it_takes_the_smallest_box_around_the_word(self):
        """The page encloses the word too, and tapping the page is not
        pressing the button."""
        driver, _ = self._driver()
        found = macros._store_update_button(driver)
        assert (found["x"], found["y"]) == (831, 93)

    def test_the_neighbouring_button_is_not_the_one_pressed(self):
        """Uninstall sits beside Update on the same row, the same shape, and
        it is the one press on this page that cannot be taken back."""
        driver, _ = self._driver()
        found = macros._store_update_button(driver)
        assert found["x"] != 520

    def test_last_updated_is_not_an_update_button(self):
        """"Last updated Aug 10, 2026" is a few rows under the button, and it
        contains the word. Whole labels only, for exactly this reason."""
        driver, _ = self._driver([
            ("Last updated Aug 10, 2026", False, (520, 145, 79, 9)),
            ("", True, (0, 0, 1600, 720)),
        ])
        assert macros._store_update_button(driver) is None

    # The listing of an app that is NOT installed: no Update, no Uninstall,
    # one Install for this app — and then the rows of other apps the Store
    # suggests, each with an Install of its own.
    ABSENT_PAGE = [
        ("", True, (831, 93, 306, 25)),          # this app's Install button
        ("Instalar", False, (972, 100, 24, 11)),
        ("Mobile Caregiver+", False, (571, 49, 104, 17)),
        ("", True, (831, 400, 200, 20)),         # a SUGGESTED app's button
        ("Instalar", False, (900, 405, 24, 11)),  # ...smaller than ours
        ("", True, (0, 0, 1600, 720)),
    ]

    def test_a_reinstall_presses_install_not_nothing(self):
        """An app uninstalled to clear its local state has no Update on its
        listing, only Install — and the one moment the phone genuinely needs
        the Store was the one it could not answer."""
        driver, _ = self._driver(self.ABSENT_PAGE)
        found = macros._store_install_button(driver)
        assert found is not None, "the Store's Install button was not found"
        assert (found["x"], found["y"]) == (831, 93)

    def test_a_suggested_app_is_never_the_one_installed(self):
        """A listing shows other apps below, each with an Install, and the
        smallest-box rule would happily take one of those. Only the FIRST
        label counts: the app's own button comes before the suggestions."""
        driver, _ = self._driver(self.ABSENT_PAGE)
        found = macros._store_install_button(driver)
        assert found["y"] != 400, "it pressed a suggested app's Install"

    def test_install_words_are_not_accepted_on_an_update(self):
        """The two cases carry different risk and do not share a label list.
        Nothing else on an update listing says "Update", so the update path
        can take the smallest box; an install listing is full of Installs."""
        driver, _ = self._driver(self.ABSENT_PAGE)
        assert macros._store_update_button(driver) is None

    def test_an_absent_package_takes_the_install_path(self):
        """`versions.of` answers with nothing for a package the phone does
        not have, and that is what tells the walk which word to look for."""
        driver, _ = self._driver(self.ABSENT_PAGE)
        self._run(driver, [{}, {"code": "981"}])
        driver.tap.assert_called_once()
        (point,), = driver.tap.call_args.args,
        assert point == [(831 + 306 // 2, 93 + 25 // 2)]

    def test_it_waits_for_the_version_to_change_not_for_the_store_to_say_so(
            self):
        """Play's "Open" is the same button that said "Update", drawn by the
        one app here guaranteed to be newer than anything written about it.
        `dumpsys package` answers the actual question."""
        driver, _ = self._driver()
        steps = []
        self._run(driver,
                  [{"code": "979"}, {"code": "979"}, {"code": "980"}], steps)
        assert "macro.step.installing" in steps

    def test_an_install_that_never_lands_is_a_failure_not_a_success(self):
        driver, _ = self._driver()
        with pytest.raises(RuntimeError, match="did not finish"):
            self._run(driver, [{"code": "979"}])

    def test_and_it_still_puts_the_app_back_in_front(self):
        """However it ends. Leaving the phone parked in the Play Store is the
        one outcome worse than not having tried."""
        driver, _ = self._driver()
        steps = []
        with pytest.raises(RuntimeError):
            self._run(driver, [{"code": "979"}], steps)
        assert "macro.step.launching" in steps

    def test_a_store_offering_nothing_says_so_rather_than_waiting(self):
        """Which is what a phone whose update already landed in the
        background looks like. Not a failure of the phone — a fact."""
        driver, _ = self._driver([("Open", False, (972, 100, 24, 11)),
                                  ("", True, (831, 93, 306, 25))])
        with pytest.raises(RuntimeError, match="not offering an update"):
            self._run(driver, [{"code": "979"}])

    def test_update_all_is_never_what_it_presses(self):
        """On a Store landing page that button updates eleven apps nobody
        asked about."""
        driver, _ = self._driver([
            ("Actualizar todo", False, (972, 100, 60, 11)),
            ("", True, (831, 93, 306, 25)),
        ])
        with pytest.raises(RuntimeError, match="not offering an update"):
            self._run(driver, [{"code": "979"}])
        driver.tap.assert_not_called()

    def test_it_refuses_when_the_phone_is_not_showing_a_care_app(self):
        from unittest.mock import MagicMock, patch as patch_mod

        with patch_mod.object(macros, "_last_care_package",
                              lambda: "com.android.chrome"):
            with pytest.raises(RuntimeError, match="care apps"):
                macros.MACROS["update_app"].run(MagicMock(), lambda _k: None)

    def test_it_refuses_for_the_retired_app(self):
        from unittest.mock import MagicMock, patch as patch_mod

        with patch_mod.object(macros, "_last_care_package",
                              lambda: "com.hhaexchange.caregiver"):
            with pytest.raises(RuntimeError, match="retired"):
                macros.MACROS["update_app"].run(MagicMock(), lambda _k: None)

    def test_the_stitched_page_is_thrown_away_after_an_update(self):
        """The whole-page cache is keyed by app, not by version — so a
        document from five minutes ago is a picture of software that is no
        longer on the phone."""
        driver, _ = self._driver()
        calls = self._run(driver, [{"code": "979"}, {"code": "980"}])
        assert calls["forgot"] == [self.MC]

    def test_it_asks_first_and_is_not_a_standing_button(self):
        """It replaces the app this project is written against, and there is
        no going back to the old build from the phone."""
        assert "update_app" in macros.CONFIRM
        assert "update_app" not in macros.OPERATIONS

    def test_both_languages_can_ask(self):
        import json as json_mod
        from pathlib import Path

        base = Path(__file__).resolve().parents[1] / "src/apt_log/ui/locales"
        for name in ("en.json", "es.json"):
            words = json_mod.loads((base / name).read_text(encoding="utf-8"))
            for key in ("macro.update_app", "macro.sure.update_app",
                        "macro.sure.restart_phone", "macro.step.opening_store",
                        "macro.step.updating", "macro.step.installing"):
                assert words.get(key), f"{key} missing from {name}"


class TestWaitingCostsRealTime:
    """`wait_for` is the most-used helper in this file and the most expensive
    thing in the suite when it is mocked wrongly.

    Patching `time.sleep` to a no-op looks like the way to make a test fast.
    It is the opposite: the deadline is real time, so a predicate that never
    comes true stops pausing between polls and spins flat out until the
    timeout passes anyway — the same seconds, now at full CPU. Four tests did
    that and cost the Pi's deploy gate twenty-five seconds every run.

    These pin the property `conftest.fast_clock` depends on, so the fix cannot
    quietly stop working.
    """

    def test_it_gives_up_when_the_clock_passes_the_deadline(self):
        with patch("apt_log.macros.time.sleep"), fast_clock(step=0.5):
            assert macros.wait_for(lambda: False, timeout=2.0) is False

    def test_it_still_polls_while_it_waits(self):
        """Not merely "returns False quickly" — a wait that never asks is not
        a wait, and would pass a test that only checked the answer."""
        asked = []
        with patch("apt_log.macros.time.sleep"), fast_clock(step=0.5):
            macros.wait_for(lambda: asked.append(1) or False, timeout=2.0)
        assert len(asked) > 1

    def test_a_predicate_that_comes_true_stops_the_wait(self):
        asked = []
        with patch("apt_log.macros.time.sleep"), fast_clock(step=0.5):
            got = macros.wait_for(lambda: len(asked) >= 2 or asked.append(1),
                                  timeout=30.0)
        assert got is True
        assert len(asked) == 2

    def test_a_screen_mid_transition_reads_as_a_no_not_a_crash(self):
        """The reason the loop swallows exceptions: a tree read while the app
        is redrawing raises, and that is "not yet", not a failure."""
        def exploding():
            raise RuntimeError("stale element")

        with patch("apt_log.macros.time.sleep"), fast_clock(step=0.5):
            assert macros.wait_for(exploding, timeout=2.0) is False


class TestUpdatingAnAppThatIsNotInFront:
    """The wall card can only ever offer the app that raised a wall, and only
    Mobile Caregiver+ has wall wording written down. On the other two there
    would be no way to update at all until one of them blocked itself — which
    is the moment you least want to be discovering the path.

    So one macro per app, named, offered from the console's version panel.
    Named rather than parameterised because `/macro` takes a name from the
    registry and nothing else: a route that accepted a package from a browser
    would be a route that installs whatever it is handed.
    """

    @pytest.mark.parametrize("macro,package", [
        ("update_hhax_uma", "com.hhaexchange.uma"),
        ("update_mobile_caregiver", "com.tellus.evv.v2"),
        ("update_inmyteam", "com.inmyteam.inmyteam"),
    ])
    def test_each_app_has_one_and_it_comes_back_to_that_app(self, macro,
                                                            package):
        from unittest.mock import patch as patch_mod

        driver, _ = TestAnsweringTheUpdateWall()._driver()
        calls = []
        seen = [{"code": "1"}, {"code": "2"}]

        def front():
            return package if any("monkey" in a for a in calls) \
                else "com.android.vending"

        def version_of(_p, serial=None):
            return seen.pop(0) if len(seen) > 1 else seen[0]

        with patch_mod.object(macros, "_front_package", front), \
                patch_mod.object(macros, "wake_display", lambda: None), \
                patch_mod.object(macros, "_forget_stitched", lambda _p: None), \
                patch_mod("apt_log.feed._adb",
                          lambda args, *a, **k: calls.append(args)), \
                patch_mod("apt_log.versions.of", version_of), \
                patch_mod("apt_log.versions.check", lambda **k: []), \
                patch_mod.object(macros, "STORE_POLL", 0.0), \
                patch_mod.object(macros, "STORE_BUTTON_WAIT", 0.0), \
                patch_mod.object(macros, "STORE_INSTALL_TIMEOUT", 0.6):
            macros.MACROS[macro].run(driver, lambda _k: None)

        sent = [" ".join(a) for a in calls]
        assert any(f"market://details?id={package}" in line for line in sent)
        # ...and comes back to THAT app, not to whatever happened to be in
        # front when somebody pressed the button on the console.
        assert any("monkey" in line and package in line for line in sent)

    def test_it_does_not_care_what_is_in_front(self):
        """The whole point of the named ones: the console can update an app
        the phone is not currently showing."""
        import inspect

        source = inspect.getsource(macros._update_app_for)
        assert "_last_care_package" not in source

    def test_the_retired_app_has_no_update_macro(self):
        """It is off the picker and the phone never goes there; an update to
        it changes nothing."""
        assert not any("legacy" in name for name in macros.MACROS
                       if name.startswith("update_"))

    def test_the_store_has_no_update_macro_either(self):
        """It updates itself, and it is not somewhere the phone is sent."""
        assert not any("vending" in name or "play" in name
                       for name in macros.MACROS if name.startswith("update_"))


class TestAMacroCannotOutliveItsProcess:
    """Caught live, and it had the phone loose for thirteen minutes.

    Auto sign-in fired for inMyTeam at 13:18:18 and wrote "running". A deploy
    restarted the feed at 13:18:19 and killed the thread mid-macro. Nothing
    wrote a terminal state, so the file said "running" until something else
    happened to run — which nothing did, because the two things that read
    that flag both stand down for it.

    The containment watchdog stands down for a macro in flight, so the phone
    sat outside its care apps unwatched. Auto-auth refuses to stack onto a
    running macro, so the interrupted sign-in could never restart, and the
    app stayed on the marketing splash where it was found.
    """

    def _runner(self, tmp_path):
        return macros.Runner(tmp_path / "req.json", tmp_path / "status.json",
                             screen_path=tmp_path / "screen.json",
                             viewers_path=tmp_path / "viewers.json")

    def test_a_running_status_from_a_dead_process_is_cleared(self, tmp_path):
        macros.write_status(
            macros.Status(id="abc", name="inmyteam_login", state="running",
                          step="macro.step.launching"),
            tmp_path / "status.json")
        self._runner(tmp_path)._reconcile()
        after = macros.read_status(tmp_path / "status.json")
        assert after.state == "failed"
        assert "interrupted" in after.error

    def test_it_keeps_what_the_macro_was_so_the_line_still_reads(self,
                                                                tmp_path):
        """"Something was interrupted" is worth less than naming which."""
        macros.write_status(
            macros.Status(id="abc", name="inmyteam_login", state="running",
                          step="macro.step.launching"),
            tmp_path / "status.json")
        self._runner(tmp_path)._reconcile()
        after = macros.read_status(tmp_path / "status.json")
        assert after.name == "inmyteam_login"
        assert after.step == "macro.step.launching"

    @pytest.mark.parametrize("state", ["done", "failed", "idle"])
    def test_a_finished_macro_is_left_exactly_as_it_was(self, tmp_path,
                                                        state):
        macros.write_status(macros.Status(id="abc", name="rescan",
                                          state=state, step="x"),
                            tmp_path / "status.json")
        self._runner(tmp_path)._reconcile()
        assert macros.read_status(tmp_path / "status.json").state == state

    def test_no_status_at_all_is_not_an_error(self, tmp_path):
        self._runner(tmp_path)._reconcile()
        assert macros.read_status(tmp_path / "status.json").state == "idle"

    def test_starting_the_runner_reconciles(self, tmp_path):
        """The clearing has to happen on start, not on the first request —
        the watchdog and auto-auth read the flag long before any request."""
        import inspect

        assert "_reconcile" in inspect.getsource(macros.Runner.start)

    def test_the_watchdog_stands_down_only_for_a_live_macro(self, tmp_path):
        """The pairing this exists to protect: an interrupted macro must not
        keep containment switched off."""
        from apt_log import feed as feed_mod

        macros.write_status(
            macros.Status(id="abc", name="inmyteam_login", state="running"),
            tmp_path / "status.json")
        self._runner(tmp_path)._reconcile()
        with patch.object(macros, "STATUS_PATH", tmp_path / "status.json"):
            assert macros.read_status().state != "running"
        assert feed_mod.CONTAIN_DWELL > 0      # the watchdog is still armed


class TestTypingTheCodeItself:
    """When the account's number belongs to the phone the controller drives,
    the text is in its inbox and the relay through a person is six digits
    being retyped from two feet away.

    The whole design rests on degrading well: where the code lands on
    somebody ELSE's phone — which is where this started, and where it still
    is today — the inbox holds nothing from that sender and the walk must
    reach the human path exactly as before.
    """

    def _driver(self, asking=True, boxes=1, verify=True):
        from unittest.mock import MagicMock

        driver = MagicMock()
        box = MagicMock()
        box.is_displayed.return_value = True
        button = MagicMock()
        button.is_displayed.return_value = True

        def find(_how, xpath):
            if "EditText" in xpath:
                return [box] * boxes
            if "verify" in xpath.lower():
                return [button] if verify else []
            return []

        driver.find_elements.side_effect = find
        type(driver).page_source = property(
            lambda self: "Enter your code" if asking else "Visits")
        return driver, box, button

    def test_a_fresh_code_is_typed_and_verified(self):
        from unittest.mock import patch as patch_mod

        driver, box, button = self._driver()
        # The app stops asking once the code lands.
        asking = {"still": True}
        type(driver).page_source = property(
            lambda self: "Enter your code" if asking["still"] else "Visits")
        button.click.side_effect = lambda: asking.__setitem__("still", False)

        steps = []
        with patch_mod("apt_log.sms.newest_after", return_value=(1234.0, "604820")), \
                patch_mod.object(macros, "_push_the_code") as pushed, \
                patch_mod("apt_log.macros.time.sleep"), fast_clock():
            done = macros._fill_in_the_code(driver, steps.append, sent=0.0)

        assert done is True
        box.send_keys.assert_called_once_with("604820")
        button.click.assert_called_once()
        pushed.assert_called_once_with("604820")

    def test_the_box_is_cleared_before_the_code_goes_in(self):
        """It can already hold a rejected attempt, and inMyTeam appends."""
        from unittest.mock import patch as patch_mod

        driver, box, _ = self._driver()
        with patch_mod("apt_log.sms.newest_after", return_value=(1234.0, "604820")), \
                patch_mod.object(macros, "_push_the_code"), \
                patch_mod("apt_log.macros.time.sleep"), fast_clock():
            macros._fill_in_the_code(driver, lambda _s: None, sent=0.0)
        box.clear.assert_called_once()

    def test_no_code_hands_back_to_the_human_path(self):
        """The case that is true TODAY: the text goes to somebody else."""
        from unittest.mock import patch as patch_mod

        driver, box, _ = self._driver()
        with patch_mod("apt_log.sms.newest_after", return_value=(0.0, "")):
            assert macros._fill_in_the_code(
                driver, lambda _s: None, sent=0.0) is False
        box.send_keys.assert_not_called()

    def test_the_walk_still_notifies_when_no_code_arrives(self):
        """End to end: nothing typed, the person is told, and the console
        ends on "waiting" rather than on "reading"."""
        import itertools

        from unittest.mock import patch as patch_mod

        from apt_log.secrets import INMYTEAM_PHONE, MemorySecretProvider

        steps = []
        state = {"at": "splash"}
        driver = TestInMyTeamWalksToTheCode()._driver(state)
        with patch_mod("apt_log.macros.wake_display"), \
                patch_mod("apt_log.secrets.FileSecretProvider",
                          return_value=MemorySecretProvider(
                              **{INMYTEAM_PHONE: "3055550123"})), \
                patch_mod("apt_log.sms.newest_after", return_value=(0.0, "")), \
                patch_mod.object(macros, "_say_the_code_is_waiting") as told, \
                patch_mod("apt_log.macros.time.sleep"), \
                patch_mod("apt_log.macros.time.monotonic",
                          side_effect=itertools.count(step=0.5)):
            macros.MACROS["inmyteam_login"].run(driver, steps.append)
        told.assert_called_once()
        assert steps[-1] == "macro.step.awaiting_code"

    def test_a_screen_that_moved_is_not_typed_into(self):
        """Between asking and answering the screen can change. Six digits at
        whatever is in front now is the failure this avoids."""
        from unittest.mock import patch as patch_mod

        driver, box, _ = self._driver(boxes=0)
        with patch_mod("apt_log.sms.newest_after", return_value=(1234.0, "604820")):
            assert macros._fill_in_the_code(
                driver, lambda _s: None, sent=0.0) is False
        box.send_keys.assert_not_called()

    def test_two_fields_are_too_ambiguous_to_type_into(self):
        from unittest.mock import patch as patch_mod

        driver, box, _ = self._driver(boxes=2)
        with patch_mod("apt_log.sms.newest_after", return_value=(1234.0, "604820")):
            assert macros._fill_in_the_code(
                driver, lambda _s: None, sent=0.0) is False
        box.send_keys.assert_not_called()

    def test_a_code_the_app_rejects_is_not_reported_as_signed_in(self):
        """inMyTeam's complaint is a dialog absent from the tree, so the only
        honest signal is that it is STILL asking."""
        from unittest.mock import patch as patch_mod

        driver, _, _ = self._driver(asking=True)
        with patch_mod("apt_log.sms.newest_after", return_value=(1234.0, "604820")), \
                patch_mod.object(macros, "_push_the_code"), \
                patch_mod("apt_log.macros.time.sleep"), fast_clock():
            assert macros._fill_in_the_code(
                driver, lambda _s: None, sent=0.0) is False

    def test_a_missing_verify_button_is_not_a_failure(self):
        """The control is a clickable View with its caption in a child, and
        Enter on the field submits too. So "no button" means "typed, now see
        whether it stopped asking" rather than an error."""
        from unittest.mock import MagicMock, patch as patch_mod

        asking = {"still": True}
        box = MagicMock()
        box.is_displayed.return_value = True
        # Typing is what submits when there is no button to press.
        box.send_keys.side_effect = lambda _c: asking.__setitem__("still", False)

        driver = MagicMock()
        driver.find_elements.side_effect = (
            lambda _how, xpath: [box] if "EditText" in xpath else [])
        type(driver).page_source = property(
            lambda self: "Enter your code" if asking["still"] else "Visits")

        with patch_mod("apt_log.sms.newest_after", return_value=(1234.0, "604820")), \
                patch_mod.object(macros, "_push_the_code"), \
                patch_mod("apt_log.macros.time.sleep"), fast_clock():
            done = macros._fill_in_the_code(driver, lambda _s: None, sent=0.0)
        assert done is True
        box.send_keys.assert_called_once_with("604820")

    def test_the_code_goes_by_push_and_never_by_the_relay(self):
        """The relay is a public topic on somebody else's server, which is
        not a place for a live second factor."""
        import inspect

        source = inspect.getsource(macros._push_the_code)
        assert "push.send" in source
        assert "notify" not in source


class TestTheCodeIsClaimedRatherThanBroadcast:
    """Who gets the code the controller just used: nobody.

    This class used to assert the opposite — that the code went out BY TEXT
    before it was typed — and that reasoning was half right. The people on
    that list ARE the fallback for this walk going wrong, which is why every
    failure path below still texts. What it missed is the success case.

    One phone holds the SIM and three people sign in against it. A code this
    walk consumed and then texted onward is a SPENT code landing on three
    phones: somebody types it, inMyTeam refuses it, the field clears, a
    dialog the tree cannot see appears, and one of a limited number of
    attempts is gone. The person who actually needed a code is left worse off
    than if nothing had been sent at all.

    So: claimed on the way in, released and texted on every way out that is
    not a successful sign-in.
    """

    def _driver(self, **kwargs):
        return TestTypingTheCodeItself()._driver(**kwargs)

    def test_a_successful_sign_in_texts_nobody(self):
        from unittest.mock import patch as patch_mod

        driver, box, button = self._driver()
        asking = {"still": True}
        type(driver).page_source = property(
            lambda self: "Enter your code" if asking["still"] else "Visits")
        button.click.side_effect = lambda: asking.__setitem__("still", False)

        with patch_mod("apt_log.sms.newest_after",
                       return_value=(1234.0, "604820")), \
                patch_mod.object(macros, "_push_the_code"), \
                patch_mod.object(macros, "_pass_the_code_on") as texted, \
                patch_mod("apt_log.macros.time.sleep"), fast_clock():
            assert macros._fill_in_the_code(
                driver, lambda _s: None, sent=0.0) is True
        texted.assert_not_called()

    def test_the_code_it_takes_is_claimed(self):
        """Which is what makes the broadcast and the page skip it."""
        from unittest.mock import patch as patch_mod

        driver, box, button = self._driver()
        asking = {"still": True}
        type(driver).page_source = property(
            lambda self: "Enter your code" if asking["still"] else "Visits")
        button.click.side_effect = lambda: asking.__setitem__("still", False)

        with patch_mod("apt_log.sms.newest_after",
                       return_value=(1234.0, "604820")), \
                patch_mod.object(macros, "_push_the_code"), \
                patch_mod("apt_log.sms.claim") as claimed, \
                patch_mod("apt_log.macros.time.sleep"), fast_clock():
            macros._fill_in_the_code(driver, lambda _s: None, sent=0.0)
        claimed.assert_called_once_with(1234.0)

    def test_a_failed_sign_in_gives_the_code_back(self):
        """Released BEFORE it is texted, so the forwarder can see it."""
        from unittest.mock import patch as patch_mod

        driver, _, _ = self._driver(boxes=0)
        order = []
        with patch_mod("apt_log.sms.newest_after",
                       return_value=(1234.0, "604820")), \
                patch_mod("apt_log.sms.claim"), \
                patch_mod("apt_log.sms.release",
                          lambda w: order.append("released")), \
                patch_mod.object(macros, "_pass_the_code_on",
                                 lambda: order.append("texted")):
            assert macros._fill_in_the_code(
                driver, lambda _s: None, sent=0.0) is False
        assert order == ["released", "texted"]

    def test_it_goes_out_even_when_the_screen_moved(self):
        """No box to type into is precisely when somebody else needs the
        code — and the version that forwarded last would send nothing."""
        from unittest.mock import patch as patch_mod

        driver, box, _ = self._driver(boxes=0)
        with patch_mod("apt_log.sms.newest_after", return_value=(1234.0, "604820")), \
                patch_mod.object(macros, "_pass_the_code_on") as texted:
            assert macros._fill_in_the_code(
                driver, lambda _s: None, sent=0.0) is False
        texted.assert_called_once()

    def test_nothing_is_forwarded_when_no_code_arrived(self):
        from unittest.mock import patch as patch_mod

        driver, _, _ = self._driver()
        with patch_mod("apt_log.sms.newest_after", return_value=(0.0, "")), \
                patch_mod.object(macros, "_pass_the_code_on") as texted:
            macros._fill_in_the_code(driver, lambda _s: None, sent=0.0)
        texted.assert_not_called()

    def test_a_carrier_problem_does_not_cost_the_sign_in(self):
        """This is a courtesy to people who are not at the phone. The walk
        that IS at the phone is one step from done."""
        from unittest.mock import patch as patch_mod

        driver, box, button = self._driver()
        asking = {"still": True}
        type(driver).page_source = property(
            lambda self: "Enter your code" if asking["still"] else "Visits")
        button.click.side_effect = lambda: asking.__setitem__("still", False)

        with patch_mod("apt_log.sms.newest_after", return_value=(1234.0, "604820")), \
                patch_mod.object(macros, "_push_the_code"), \
                patch_mod("apt_log.sms.forward_any_new",
                          side_effect=RuntimeError("no signal")), \
                patch_mod("apt_log.macros.time.sleep"), fast_clock():
            assert macros._fill_in_the_code(
                driver, lambda _s: None, sent=0.0) is True

    def test_the_walk_skips_the_poll_interval_but_not_the_dedup(self):
        """It has just spent a minute waiting for this code. `force` is the
        throttle only — the tick behind it will not send a second copy."""
        from unittest.mock import patch as patch_mod

        with patch_mod("apt_log.sms.forward_any_new", return_value=1) as fwd:
            macros._pass_the_code_on()
        fwd.assert_called_once_with(force=True)


class TestTheCooldownSurvivesARestart:
    """Reported from the field as "over 100 notifications", with a lock
    screen of identical "inMyTeam needs the code" banners.

    The cooldowns are the only thing between a login screen and a sign-in
    attempt every few seconds, and for inMyTeam every attempt SENDS A TEXT
    MESSAGE to a real person. They lived in the Runner's memory — so a
    restart forgot them, and the feed restarts on every deploy. Ten deploys
    in an afternoon was ten texts nobody asked for and ten steps toward the
    app's rate limit.
    """

    def _runner(self, tmp_path):
        return macros.Runner(tmp_path / "req.json", tmp_path / "status.json",
                             screen_path=tmp_path / "screen.json",
                             viewers_path=tmp_path / "viewers.json")

    def test_a_firing_is_written_down(self, tmp_path):
        import json as json_mod

        runner = self._runner(tmp_path)
        runner._auto_auth_seen = {"inmyteam_login": 1234.0}
        runner._remember_auto_auth()
        stored = json_mod.loads(
            (tmp_path / "auto-auth.json").read_text(encoding="utf-8"))
        assert stored == {"inmyteam_login": 1234.0}

    def test_a_fresh_runner_reads_it_back(self, tmp_path):
        """The whole point: this is a NEW process, as after a deploy."""
        first = self._runner(tmp_path)
        first._auto_auth_seen = {"inmyteam_login": 1234.0}
        first._remember_auto_auth()

        second = self._runner(tmp_path)
        second._recall_auto_auth()
        assert second._auto_auth_seen == {"inmyteam_login": 1234.0}

    def test_starting_a_runner_recalls_before_it_can_fire(self, tmp_path):
        import inspect

        source = inspect.getsource(macros.Runner.start)
        assert "_recall_auto_auth" in source

    def test_a_recent_firing_still_gates_after_a_restart(self, tmp_path):
        """The behaviour the whole change exists for."""
        first = self._runner(tmp_path)
        first._auto_auth_seen = {"inmyteam_login": time.time() - 60}
        first._remember_auto_auth()

        second = self._runner(tmp_path)
        second._recall_auto_auth()
        last = second._auto_auth_seen["inmyteam_login"]
        assert time.time() - last < macros.SMS_AUTH_COOLDOWN

    def test_an_old_firing_does_not_gate_forever(self, tmp_path):
        first = self._runner(tmp_path)
        first._auto_auth_seen = {
            "inmyteam_login": time.time() - macros.SMS_AUTH_COOLDOWN - 60}
        first._remember_auto_auth()

        second = self._runner(tmp_path)
        second._recall_auto_auth()
        last = second._auto_auth_seen["inmyteam_login"]
        assert time.time() - last > macros.SMS_AUTH_COOLDOWN

    def test_a_clock_that_moved_backwards_cannot_park_it_forever(self):
        """A timestamp in the future is a reading that cannot be trusted, not
        a cooldown with a long time left to run."""
        import inspect

        source = inspect.getsource(macros.Runner.maybe_auto_auth)
        assert "0 <= now - last" in source

    def test_an_unreadable_file_is_not_fatal(self, tmp_path):
        (tmp_path / "auto-auth.json").write_text("{ not json",
                                                 encoding="utf-8")
        runner = self._runner(tmp_path)
        runner._recall_auto_auth()
        assert runner._auto_auth_seen == {}

    def test_rubbish_in_the_file_is_ignored_rather_than_trusted(self, tmp_path):
        import json as json_mod

        (tmp_path / "auto-auth.json").write_text(
            json_mod.dumps({"inmyteam_login": "soon", "ok": 12.0}),
            encoding="utf-8")
        runner = self._runner(tmp_path)
        runner._recall_auto_auth()
        assert runner._auto_auth_seen == {"ok": 12.0}

    def test_failing_to_record_never_stops_the_sign_in(self, tmp_path):
        runner = self._runner(tmp_path)
        runner._auto_auth_seen = {"inmyteam_login": 1.0}
        with patch("apt_log.macros.os.replace", side_effect=OSError("full")):
            runner._remember_auto_auth()      # must not raise


class TestTheSameNoticeIsNotSentTwice:
    """The second guard, behind the cooldown and not instead of it. iOS does
    not reliably collapse notifications by tag the way the service worker
    asks, so a repeat is a second identical banner telling her nothing."""

    def test_the_first_notice_goes_out(self, tmp_path):
        with patch.object(macros, "TOLD_PATH", tmp_path / "told.json"), \
                patch("apt_log.push.send", return_value=1) as pushed, \
                patch("apt_log.notify.send"):
            macros._say_the_code_is_waiting()
        pushed.assert_called_once()

    def test_the_second_one_does_not(self, tmp_path):
        with patch.object(macros, "TOLD_PATH", tmp_path / "told.json"), \
                patch("apt_log.push.send", return_value=1) as pushed, \
                patch("apt_log.notify.send"):
            macros._say_the_code_is_waiting()
            macros._say_the_code_is_waiting()
            macros._say_the_code_is_waiting()
        assert pushed.call_count == 1

    def test_the_relay_is_not_told_about_a_code_at_all(self, tmp_path):
        """It used to carry a copy, and the repeat guard covered both roads.
        It carries none now: the relay is a PUBLIC topic, and the controller
        reads the texted code off the handset itself and types it unaided, so
        there is nobody to summon and no reason to say so in the open.

        The relay is untouched for what it was built for — REQ-9's machine
        failures, which must go out even when this portal is the broken
        thing."""
        with patch.object(macros, "TOLD_PATH", tmp_path / "told.json"), \
                patch("apt_log.push.send", return_value=1), \
                patch("apt_log.notify.send") as relayed:
            macros._say_the_code_is_waiting()
            macros._say_the_code_is_waiting()
        relayed.assert_not_called()

    def test_a_notice_speaks_for_the_same_window_as_the_cooldown(self):
        """It is the same event — a code asked for and not yet used."""
        assert macros.TOLD_QUIET == macros.SMS_AUTH_COOLDOWN

    def test_once_the_window_passes_it_speaks_again(self, tmp_path):
        told = tmp_path / "told.json"
        with patch.object(macros, "TOLD_PATH", told), \
                patch("apt_log.push.send", return_value=1) as pushed, \
                patch("apt_log.notify.send"):
            macros._say_the_code_is_waiting()
            told.write_text(
                '{"at": %f}' % (time.time() - macros.TOLD_QUIET - 60),
                encoding="utf-8")
            macros._say_the_code_is_waiting()
        assert pushed.call_count == 2

    def test_no_mark_at_all_means_nobody_has_been_told(self, tmp_path):
        assert macros._told_recently(tmp_path / "nothing.json") is False

    def test_an_unreadable_mark_errs_toward_telling_her(self, tmp_path):
        """Between a duplicate notice and a missed one, the missed one is
        worse: the app is waiting and nobody knows."""
        bad = tmp_path / "told.json"
        bad.write_text("{ not json", encoding="utf-8")
        assert macros._told_recently(bad) is False


class TestBackToTheAppsOwnFirstPage:
    """Reported as the thing that made a wrong tap feel like a dead end: "if
    I click on the wrong patient then what, I'm stuck? I need to open the app
    again?"

    Reopening works and costs a sign-in nobody needed — the session was alive
    the whole time and the app was simply three screens deep.
    """

    def _driver(self):
        from unittest.mock import MagicMock

        return MagicMock()

    def _run(self, screens, packages=None, pkg="com.hhaexchange.uma"):
        """Drive the walk over a scripted sequence of screens.

        HHAeXchange+ rather than Mobile Caregiver+, and that is the point of
        this class: it exercises the ATLAS path, where `screen_for` is the
        answer. Mobile Caregiver+ has a page id instead (HOME_PAGE_IDS) and
        never consults `screen_for` at all, so scripting it here would
        script something the walk no longer reads.
        """
        from unittest.mock import patch as patch_mod

        seen = {"backs": 0, "activated": 0}
        pages = list(screens)
        focus = list(packages or [pkg] * len(screens))
        driver = self._driver()
        driver.activate_app.side_effect = (
            lambda _p: seen.__setitem__("activated", seen["activated"] + 1))

        def a_back(action, serial=None):
            seen["backs"] += 1

        with patch_mod.object(macros, "_front_package", return_value=pkg), \
                patch_mod("apt_log.feed.current_focus",
                          side_effect=lambda *a, **k:
                              (focus.pop(0) if focus else pkg) + "/x"), \
                patch_mod("apt_log.feed.screen_for",
                          side_effect=lambda *a, **k:
                              pages.pop(0) if pages else "home"), \
                patch_mod("apt_log.device.send_ui_action", a_back), \
                patch_mod.object(macros, "_tree", lambda: ""), \
                patch_mod.object(macros, "_forget_stitched", lambda _a: None), \
                patch_mod("apt_log.macros.time.sleep"):
            macros._app_home(driver, lambda _s: None)
        return seen

    def test_already_home_presses_nothing(self):
        """The commonest case, and the one a version that always pressed
        Back would get wrong by walking out of the app."""
        assert self._run(["home"])["backs"] == 0

    def test_it_walks_back_until_it_recognises_the_front_page(self):
        assert self._run(["visit", "visit", "home"])["backs"] == 2

    def test_a_picker_counts_as_the_beginning(self):
        """For an account with more than one agency, choosing IS the first
        thing the app asks."""
        assert self._run(["visit", "agency"])["backs"] == 1

    def test_it_gives_up_rather_than_pressing_for_ever(self):
        """An app whose pages nobody has mapped answers "unknown" to every
        question. Without a ceiling this walks it backwards out of itself,
        which is the exact fault it exists to fix."""
        seen = self._run(["unknown"] * 12)
        assert seen["backs"] == macros.BACKS_TO_HOME
        # ...and then puts the app back in front rather than leaving her
        # wherever the last press landed.
        assert seen["activated"] == 1

    def test_leaving_the_app_undoes_itself_and_stops(self):
        """Back from an app's root pops the task stack into whatever was
        under it. One press out is a mistake; two is a pattern."""
        seen = self._run(["visit", "visit"],
                         packages=["com.hhaexchange.uma", "com.other.app"])
        assert seen["activated"] == 1
        assert seen["backs"] == 1

    def test_it_refuses_outside_the_care_apps(self):
        from unittest.mock import patch as patch_mod

        with patch_mod.object(macros, "_front_package",
                              return_value="com.android.settings"):
            with pytest.raises(RuntimeError, match="care apps"):
                macros._app_home(self._driver(), lambda _s: None)

    def test_it_never_force_stops_anything(self):
        """The whole point. Closing and reopening is what she was doing by
        hand, and it spends a sign-in the live session did not need."""
        import inspect

        source = inspect.getsource(macros._app_home)
        assert "_force_stop" not in source
        assert "activate_app" in source

    def test_it_reads_the_tree_from_disk_and_not_from_the_phone(self):
        """A second `uiautomator dump` wedged the instrumentation twice, and
        a second Appium session is not possible at all."""
        import inspect

        source = inspect.getsource(macros._tree)
        assert "read_text" in source
        # The code, not the prose. This project has been bitten three times by
        # a guard that could not tell the two apart and so forbade describing
        # the bug it existed to prevent — and the comment above `_tree` names
        # `uiautomator dump` precisely because that is what must not happen.
        code = "\n".join(line for line in source.splitlines()
                         if not line.strip().startswith("#"))
        code = code[:code.index('"""')] + code[code.rindex('"""') + 3:]
        assert "uiautomator" not in code
        assert "subprocess" not in code

    def test_a_custom_tab_is_not_leaving_the_app(self):
        """HHAeXchange+ signs in through a Chrome Custom Tab, so for the
        length of that form the foreground package is Chrome and the app is
        still the app. Caught live: without this the walk read Chrome as "you
        have left", activated the app — which resumed onto the same pending
        tab — and reported success from inside a browser."""
        # Only one screen is read: while Chrome is in front the walk does
        # not ask the atlas what page it is on, because the atlas has nothing
        # to say about a browser.
        seen = self._run(["home"],
                         packages=["com.android.chrome",
                                   "com.hhaexchange.uma"],
                         pkg="com.hhaexchange.uma")
        # Backed OUT of the tab rather than activating around it.
        assert seen["backs"] == 1
        assert seen["activated"] == 0

    def test_and_a_different_app_still_is(self):
        """The allowance is one host for one app, not a general licence."""
        seen = self._run(["home"],
                         packages=["com.android.chrome",
                                   "com.tellus.evv.v2"],
                         pkg="com.tellus.evv.v2")
        assert seen["activated"] == 1
        assert seen["backs"] == 0

    def test_ending_up_somewhere_else_is_not_success(self):
        """The one outcome this macro exists to prevent is the one it must
        not call finished. The first version said so from wherever it
        stopped, and the live run caught it out on the first try."""
        from unittest.mock import patch as patch_mod

        driver = self._driver()
        # The opening check sees the app; the closing one sees a browser,
        # which is exactly the shape of the live failure.
        fronts = iter(["com.hhaexchange.uma"] + ["com.android.chrome"] * 9)
        with patch_mod.object(macros, "_front_package",
                              side_effect=lambda: next(fronts)), \
                patch_mod("apt_log.feed.current_focus",
                          return_value="com.hhaexchange.uma/x"), \
                patch_mod("apt_log.feed.screen_for", return_value="home"), \
                patch_mod.object(macros, "_tree", lambda: ""), \
                patch_mod.object(macros, "_forget_stitched", lambda _a: None), \
                patch_mod("apt_log.macros.time.sleep"):
            with pytest.raises(RuntimeError, match="come back to the front"):
                macros._app_home(driver, lambda _s: None)

    def test_it_asks_the_phone_where_it_is_not_the_frozen_file(self):
        """The feed stops reading the phone while a macro holds the driver,
        so the published hierarchy is pinned to whatever was on screen when
        the macro STARTED. Answering "am I home yet" from it means pressing
        Back can never change the answer.

        Caught live on the provider picker — which HOME_SCREENS has always
        counted as home. The frozen file still held a page from the middle
        of the walk that opened the picker, so App Home pressed Back off it,
        out through AuthenticationActivity and into the Chrome sign-in tab,
        and spent a whole sign-in returning to the page it started on.

        The other tests in this class stub `screen_for` outright, so none of
        them can see which tree it was handed. This one answers FROM the
        tree, which is the only way the difference shows.
        """
        from unittest.mock import patch as patch_mod

        pkg = "com.hhaexchange.uma"
        frozen, live = "<a page the walk passed through/>", "<the picker/>"
        backs = []
        driver = self._driver()
        driver.page_source = live

        with patch_mod.object(macros, "_front_package", return_value=pkg), \
                patch_mod("apt_log.feed.current_focus",
                          return_value=pkg + "/OnboardingActivity"), \
                patch_mod("apt_log.feed.screen_for",
                          side_effect=lambda _f, tree, *a, **k:
                              "agency" if tree == live else "visit"), \
                patch_mod("apt_log.device.send_ui_action",
                          lambda *a, **k: backs.append(1)), \
                patch_mod.object(macros, "_tree", lambda: frozen), \
                patch_mod.object(macros, "_forget_stitched", lambda _a: None), \
                patch_mod("apt_log.macros.time.sleep"):
            macros._app_home(driver, lambda _s: None)

        assert backs == [], (
            "App Home walked away from the front page it was already on")

    def test_a_driver_that_will_not_answer_still_gets_a_tree(self):
        """`_live_tree` falls back to the published file when the session
        refuses. App Home must not become unusable because a read failed —
        a stale answer about a screen nothing navigated away from is still
        better than no answer."""
        from unittest.mock import patch as patch_mod, PropertyMock

        # The atlas app, like the rest of this class: the fallback under
        # test is `_live_tree`'s, and reading it through an app whose home
        # is a page id would test HOME_PAGE_IDS instead.
        pkg = "com.hhaexchange.uma"
        driver = self._driver()
        type(driver).page_source = PropertyMock(side_effect=RuntimeError("no"))
        backs = []

        with patch_mod.object(macros, "_front_package", return_value=pkg), \
                patch_mod("apt_log.feed.current_focus",
                          return_value=pkg + "/x"), \
                patch_mod("apt_log.feed.screen_for",
                          side_effect=lambda _f, tree, *a, **k:
                              "home" if tree == "<published/>" else "visit"), \
                patch_mod("apt_log.device.send_ui_action",
                          lambda *a, **k: backs.append(1)), \
                patch_mod.object(macros, "_tree", lambda: "<published/>"), \
                patch_mod.object(macros, "_forget_stitched", lambda _a: None), \
                patch_mod("apt_log.macros.time.sleep"):
            macros._app_home(driver, lambda _s: None)

        assert backs == []

    def test_it_is_registered_and_needs_no_confirmation(self):
        """It navigates. Nothing it does can be wrong enough to want a
        second press in front of it."""
        assert "app_home" in macros.MACROS
        assert "app_home" not in macros.CONFIRM


class TestAFailedWorkLogReadDoesNotLeaveTheDrawerOpen:
    """Reported mid-check-out, in the middle of a live visit: "the side bar
    showed up for no reason!!"

    It had a reason, and the reason was ours. The work-log route opens the
    nav drawer and then returned False from two places without shutting it,
    so a read that could not finish left the sidebar standing open over the
    app — on a phone in another state, with nobody in the room to close it.
    The button that failed says nothing about a drawer, so from where she is
    sitting it appears out of nowhere.
    """

    def _driver(self):
        return MagicMock()

    def _run(self, found_my_work, landed_on_my_work=True):
        """Walk the route with the drawer reached, and report whether Back
        was pressed to put it away.

        The drawer stands open throughout, which is what its Cerrar sesión
        row says — that row is on inMyTeam's drawer and on no page under it,
        which is what makes it the proof that the drawer is still in front.
        """
        backs = []
        drawer = MagicMock()

        def words(_d, *wanted):
            wanted = {w.lower() for w in wanted}
            if wanted & {w.lower() for w in macros.MY_WORK_WORDS}:
                return MagicMock() if found_my_work else None
            if wanted & {w.lower() for w in macros.SEARCH_WORDS}:
                return MagicMock() if landed_on_my_work else None
            if wanted & {w.lower() for w in macros.SIGN_OUT_WORDS}:
                return MagicMock()      # the drawer is open
            return None

        with patch.object(macros, "_back_to_the_drawer",
                          return_value=drawer), \
             patch.object(macros, "_words", side_effect=words), \
             patch.object(macros, "_where_in_app", return_value=""), \
             patch("apt_log.device.send_ui_action",
                   side_effect=lambda *a, **k: backs.append(1)), \
             patch("apt_log.macros.time.sleep"):
            ok = macros._open_my_work(self._driver(), lambda _s: None)
        return ok, backs

    def test_a_drawer_with_no_my_work_on_it_is_put_away(self):
        ok, backs = self._run(found_my_work=False)
        assert ok is False
        assert backs, "the drawer was opened and left standing"

    def test_a_press_that_did_not_land_puts_the_drawer_away_too(self):
        """The row was pressed and the app is not where it should be — the
        drawer may still be over it."""
        ok, backs = self._run(found_my_work=True, landed_on_my_work=False)
        assert ok is False
        assert backs

    def test_a_successful_walk_presses_no_back_at_all(self):
        """Nothing to recover from, and a stray Back here would walk off the
        screen the caller just asked for."""
        ok, backs = self._run(found_my_work=True, landed_on_my_work=True)
        assert ok is True
        assert backs == []

    def test_it_does_not_press_back_at_a_screen_with_no_drawer(self):
        """`_close_the_drawer` presses Back only while the drawer's own
        contents are still on screen. A Back pressed anywhere else is a
        navigation nobody asked for."""
        backs = []
        with patch.object(macros, "_words", return_value=None), \
             patch("apt_log.device.send_ui_action",
                   side_effect=lambda *a, **k: backs.append(1)), \
             patch("apt_log.macros.time.sleep"):
            macros._close_the_drawer(MagicMock())
        assert backs == []

class TestACaptionsCapitalisationIsNotItsMeaning:
    """The work-log walk failed with "the work log is not reachable from
    here" while the row it wanted sat on screen.

    inMyTeam's drawer says `Mi Trabajo`. This file asked for `Mi trabajo`,
    and XPath 1.0's contains() compares byte for byte — so one letter's case
    made the control invisible to every macro that looks for it by name.
    Read off the live phone 2026-08-29.
    """

    def test_the_needle_and_the_haystack_are_both_folded(self):
        got = macros._ci_contains("@text", "Mi Trabajo")
        assert "translate(@text," in got
        assert '"mi trabajo"' in got, "the phrase is folded too, not just the node"

    def test_the_fold_carries_the_accented_capitals(self):
        """Read in Spanish. Á folded to a is not the same character as á, so
        a table of the plain ASCII capitals alone would break Sesión."""
        for upper, lower in zip("ÁÉÍÓÚÜÑ", "áéíóúüñ"):
            assert upper in macros._FOLD_FROM
            assert lower in macros._FOLD_TO
            assert macros._FOLD_TO[macros._FOLD_FROM.index(upper)] == lower

    def test_both_halves_of_the_table_are_the_same_length(self):
        """translate() drops characters the second string is too short for,
        which would silently delete letters from every caption tested."""
        assert len(macros._FOLD_FROM) == len(macros._FOLD_TO)

    def test_the_query_would_find_the_drawers_actual_spelling(self):
        """The regression, named: the app writes Mi Trabajo and the code asks
        for Mi trabajo."""
        asked = [w for w in macros.MY_WORK_WORDS if "rabajo" in w]
        assert asked, "the Spanish caption is still one of the words tried"
        query = macros._ci_contains("@text", asked[0])
        assert "mi trabajo" in query
        # And the app's spelling folds to exactly that.
        folded = "Mi Trabajo".translate(
            str.maketrans(macros._FOLD_FROM, macros._FOLD_TO))
        assert "mi trabajo" in folded

    def test_words_asks_a_case_folded_question(self):
        seen = {}

        def find(_how, query):
            seen["query"] = query
            return []

        driver = MagicMock()
        driver.find_elements.side_effect = find
        macros._words(driver, "Mi trabajo")
        assert "translate(" in seen["query"]
        assert "mi trabajo" in seen["query"]

    def test_a_phrase_with_a_quote_in_it_is_skipped_not_interpolated(self):
        """It goes into an XPath string literal. A quote would build a broken
        expression rather than a wrong match, and no caption has ever had
        one — but a crash on a page nobody predicted is worth one line."""
        driver = MagicMock()
        driver.find_elements.side_effect = AssertionError("must not be asked")
        assert macros._words(driver, 'say "hi"') is None

class TestClearingEveryTickIsAlsoAButton:
    """"Some we have a select all we should also have a deselect all" —
    asked for after a run of taps went in wrong and every box had to be
    cleared by hand, one 32px target at a time, from another state.

    Geometry verbatim from the phone: done boxes at x 26-58, refusal boxes
    at x 868-900, on a 1080-wide screen.
    """

    def _page(self, ticked=(True, True, False)):
        els, sts = [], []
        for k, on in enumerate(ticked):
            y = 369 + 62 * k
            els.append({"cls": "CheckBox", "b": [26, y, 58, y + 32],
                        "checked": on, "enabled": True})
            # The refusal beside it, and ALWAYS on — so a rule that ignored
            # the column would have three more to clear and would say so.
            els.append({"cls": "CheckBox", "b": [868, y + 27, 900, y + 59],
                        "checked": True, "enabled": True})
            sts.append({"cls": "TextView", "b": [10, y + 3, 22, y + 29],
                        "txt": "*"})
            sts.append({"cls": "TextView", "b": [640, y + 28, 860, y + 58],
                        "txt": "*"})
        return els, sts

    def test_it_finds_the_ticks_that_are_on(self):
        els, sts = self._page()
        got = macros.done_tasks(els, sts, 1080, "com.inmyteam.inmyteam")
        assert len(got) == 2

    def test_it_never_reaches_the_refusal_column(self):
        """The refusals here are all ticked. None of them is ours to clear:
        taking one off is answering for the patient, in the other
        direction."""
        els, sts = self._page()
        got = macros.done_tasks(els, sts, 1080, "com.inmyteam.inmyteam")
        assert all(t["b"][0] < 540 for t in got)

    def test_the_column_guard_lives_in_one_place(self):
        """Both buttons read through `_starred_pairs`, so the guard cannot
        be relaxed for one and not the other."""
        import inspect

        for fn in (macros.starred_tasks, macros.starred_done):
            assert "_starred_pairs" in inspect.getsource(fn)
        assert "TASK_TICK_MAX_X" in inspect.getsource(macros._starred_pairs)

    def test_hhaexchange_clears_only_its_completed_column(self):
        els = [
            {"rid": "poc_task_item_status_completed_true", "cls": "View",
             "b": [0, 0, 10, 10], "checked": True, "enabled": True},
            {"rid": "poc_task_item_status_refused_true", "cls": "View",
             "b": [0, 0, 10, 10], "checked": True, "enabled": True},
        ]
        got = macros.poc_done(els)
        assert [e["rid"] for e in got] == [
            "poc_task_item_status_completed_true"]

    def test_it_presses_every_tick_that_is_on_and_nothing_else(self):
        taps = []
        els, sts = self._page()
        pages = [els, [dict(e, checked=(e["b"][0] > 540)) for e in els]]

        with patch.object(macros, "_done_tasks",
                          side_effect=lambda _d: macros.done_tasks(
                              pages[min(len(taps) and 1, 1)], sts, 1080,
                              "com.inmyteam.inmyteam")), \
             patch.object(macros, "_tap_xy",
                          side_effect=lambda x, y: taps.append((x, y))), \
             patch("apt_log.macros.time.sleep"):
            macros._clear_tasks(MagicMock(), lambda _s: None)
        assert len(taps) == 2
        assert all(x < 540 for x, _y in taps)

    def test_an_empty_plan_is_said_so_rather_than_pressed(self):
        steps = []
        with patch.object(macros, "_done_tasks", return_value=[]), \
             patch.object(macros, "_tap_xy",
                          side_effect=AssertionError("must press nothing")):
            macros._clear_tasks(MagicMock(), steps.append)
        assert steps[-1] == "macro.step.nothing_to_clear"

    def test_a_tick_that_would_not_clear_is_named(self):
        """The same read-back its twin does: a half-cleared plan is one she
        would have to count by hand to notice."""
        els, sts = self._page()
        with patch.object(macros, "_done_tasks",
                          side_effect=lambda _d: macros.done_tasks(
                              els, sts, 1080, "com.inmyteam.inmyteam")), \
             patch.object(macros, "_tap_xy"), \
             patch("apt_log.macros.time.sleep"):
            with pytest.raises(RuntimeError, match="did not clear"):
                macros._clear_tasks(MagicMock(), lambda _s: None)

    def test_it_is_registered_and_needs_no_confirmation(self):
        assert "clear_tasks" in macros.MACROS
        assert "clear_tasks" not in macros.CONFIRM


class TestNoMacroReferencesANameThatDoesNotExist:
    """A NameError should not have to reach the phone to be found.

    `inmyteam_sign_out` shipped referencing an `INMYTEAM` constant that does
    not exist. Everything passed — the suite never calls that macro against a
    driver — and it failed on the live handset with `NameError` and nothing
    else, because the runner records `type(exc).__name__` and discards the
    message. Two separate holes lining up: an unexercised path, and a failure
    report that names the class of the mistake without naming the mistake.

    This closes the first one statically, for every macro at once. It does
    not need a driver, a phone, or a walk to run.
    """

    def _unresolved(self, fn: ast.FunctionDef, module: ast.Module) -> set:
        known = set(dir(builtins))
        # Module-level names: assignments, defs, classes, imports.
        for node in ast.walk(module):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                known.add(node.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                known.add(node.id)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    known.add((alias.asname or alias.name).split(".")[0])
        # Everything the function itself introduces: arguments, locals,
        # comprehension targets, with/except/for bindings, nested defs.
        args = fn.args
        for a in (args.posonlyargs + args.args + args.kwonlyargs):
            known.add(a.arg)
        for a in (args.vararg, args.kwarg):
            if a:
                known.add(a.arg)
        for node in ast.walk(fn):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                known.add(node.id)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                known.add(node.name)
                for a in (node.args.posonlyargs + node.args.args
                          + node.args.kwonlyargs):
                    known.add(a.arg)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                known.add(node.name)
            elif isinstance(node, ast.arg):
                known.add(node.arg)

        used = {n.id for n in ast.walk(fn)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        return used - known

    def test_every_registered_macro_resolves(self):
        source = Path("src/apt_log/macros.py").read_text(encoding="utf-8")
        module = ast.parse(source)
        # The functions the catalogue actually hands to the runner.
        registered = set(re.findall(r"Macro\(\s*\"[^\"]+\",\s*\"[^\"]+\",\s*(\w+)",
                                    source))
        assert registered, "no macros found in the catalogue"
        checked = 0
        for node in ast.walk(module):
            if not isinstance(node, ast.FunctionDef):
                continue
            if node.name not in registered:
                continue
            checked += 1
            missing = self._unresolved(node, module)
            assert not missing, (
                f"{node.name} references undefined name(s): {sorted(missing)}")
        assert checked >= 10, f"only checked {checked} macros"


class TestSigningInMyTeamOut:
    """Driven against a fake driver, because the two bugs this macro shipped
    with were both invisible without one.

    The first was a NameError — closed statically by
    TestNoMacroReferencesANameThatDoesNotExist. The second was a TypeError:
    `_tap_element` takes a DICT read out of the published tree and indexes
    `element["b"]`, while `_the_drawer` and `_words` hand back Appium
    WebElements. Nothing catches that but calling it.
    """

    class _El:
        def __init__(self, name="el"):
            self.name = name
            self.clicked = 0

        def is_displayed(self):
            return True

        def click(self):
            self.clicked += 1

    def _driver(self, drawer=True, row=True, signs_out=True):
        drawer_el, row_el = self._El("drawer"), self._El("row")
        state = {"out": False}

        class D:
            current_package = "com.inmyteam.inmyteam"

            def find_elements(self, how, query):
                # `_words` now folds case into the XPath itself, so the
                # phrase arrives lowercased — see _ci_contains.
                q = query.lower()
                if "content-desc" in query and "navegación" in q:
                    return [drawer_el] if drawer else []
                if "cerrar sesi" in q or "sign out" in q:
                    return [row_el] if row else []
                if "EditText" in query:
                    return [self_el] if state["out"] else []
                if "comenzar" in q or "get started" in q:
                    return [self_el] if state["out"] else []
                return []

        self_el = self._El("field")
        d = D()
        row_el.click = lambda: (state.__setitem__("out", signs_out),
                                setattr(row_el, "clicked", row_el.clicked + 1))
        return d, drawer_el, row_el

    def test_it_answers_the_confirmation_dialog(self, monkeypatch):
        """`Advertencia! / ¿Desea cerrar la sesión?` with No and Sí.

        Found by running the macro and having it REFUSE: the walk verifies
        sign-out by the app asking to sign in again, so the dialog could not
        be mistaken for success. A version that trusted the drawer row
        disappearing would have reported done with it on screen.
        """
        pressed = []
        state = {"asked": False, "out": False}

        class D:
            current_package = "com.inmyteam.inmyteam"

            def find_elements(self, how, query):
                # Folded, because `_words` now folds case into the XPath.
                q = query.lower()
                if "navegación" in q:
                    return [Yes("drawer")]
                if "cerrar sesi" in q or "sign out" in q:
                    return [Yes("row")]
                if '"sí"' in q or '"yes"' in q:
                    return [Yes("yes")] if state["asked"] else []
                if "EditText" in query or "comenzar" in q:
                    return [Yes("field")] if state["out"] else []
                return []

        class Yes:
            def __init__(self, name):
                self.name = name

            def is_displayed(self):
                return True

            def click(self):
                pressed.append(self.name)
                if self.name == "row":
                    state["asked"] = True
                if self.name == "yes":
                    state["out"] = True

        monkeypatch.setattr(macros, "_freshen", lambda *a, **k: True)
        macros._inmyteam_sign_out(D(), lambda _s: None)
        assert pressed == ["drawer", "row", "yes"]

    def test_a_build_that_does_not_ask_still_signs_out(self, monkeypatch):
        """The dialog is looked for, not required."""
        driver, drawer_el, row_el = self._driver()
        monkeypatch.setattr(macros, "_freshen", lambda *a, **k: True)
        macros._inmyteam_sign_out(driver, lambda _s: None)
        assert row_el.clicked == 1

    def test_it_presses_the_drawer_then_the_sign_out(self, monkeypatch):
        driver, drawer_el, row_el = self._driver()
        monkeypatch.setattr(macros, "_freshen", lambda *a, **k: True)
        macros._inmyteam_sign_out(driver, lambda _s: None)
        assert drawer_el.clicked == 1
        assert row_el.clicked == 1

    def test_no_drawer_anywhere_is_a_refusal(self, monkeypatch):
        """A blind press in a navigation list is how the wrong menu item
        gets chosen."""
        driver, _, _ = self._driver(drawer=False)
        monkeypatch.setattr(macros, "_freshen", lambda *a, **k: True)
        monkeypatch.setattr(macros, "_back_to_the_drawer", lambda *a, **k: None)
        with pytest.raises(RuntimeError, match="drawer"):
            macros._inmyteam_sign_out(driver, lambda _s: None)

    def test_a_drawer_with_no_sign_out_on_it_is_a_refusal(self, monkeypatch):
        driver, _, _ = self._driver(row=False)
        monkeypatch.setattr(macros, "_freshen", lambda *a, **k: True)
        monkeypatch.setattr(macros, "wait_for", lambda *a, **k: False)
        with pytest.raises(RuntimeError, match="sign-out"):
            macros._inmyteam_sign_out(driver, lambda _s: None)

    def test_it_is_not_believed_until_the_app_asks_again(self, monkeypatch):
        """The drawer row vanishing proves the drawer closed, nothing more."""
        driver, _, _ = self._driver(signs_out=False)
        monkeypatch.setattr(macros, "_freshen", lambda *a, **k: True)
        real_wait = macros.wait_for
        monkeypatch.setattr(macros, "wait_for",
                            lambda p, **k: real_wait(p, timeout=0.2, poll=0.05))
        with pytest.raises(RuntimeError, match="still signed in"):
            macros._inmyteam_sign_out(driver, lambda _s: None)


class TestTheSplashButtonIsActuallyNamed:
    """`Comencemos`, which is not `Comenzar`.

    The list said "Comenzar" and the button says "Comencemos" — and
    `contains(@text, "Comenzar")` does not match it. So the sign-in walk
    could not press its own first screen, and nothing noticed, because the
    app had been signed in for as long as the walk had existed. It surfaced
    the moment a sign-out macro existed to put the phone back on that splash.
    """

    def test_the_caption_seen_on_the_live_phone_is_covered(self):
        seen = "Comencemos"
        assert any(w in seen for w in macros.SIGN_IN_START_WORDS), (
            f"{seen!r} matches none of {macros.SIGN_IN_START_WORDS}")

    def test_the_walk_and_the_signed_out_test_share_one_list(self):
        """Two copies drift, and the drift is silent — the sign-out check
        and the sign-in walk would disagree about whether the app is
        signed in."""
        source = Path("src/apt_log/macros.py").read_text(encoding="utf-8")
        assert source.count("SIGN_IN_START_WORDS = (") == 1
        assert 'by_words("Get Started"' not in source

    def test_english_is_still_covered(self):
        assert any(w in "Get Started" for w in macros.SIGN_IN_START_WORDS)


class TestAutoAuthRecognisesTheSpanishSplash:
    """The screen in the caregiver's own screenshot.

    `_IMT_LOGIN_WORDS` carried "get started" with the comment "the marketing
    splash" — in English only. The app renders Spanish, the splash says
    "Comencemos", `wants_to_sign_in` answered False, and auto-auth never
    recognised a signed-out phone as one that wants signing in. She opened
    the portal, saw the splash, and had to press it herself, which is the one
    thing auto-auth exists to prevent.

    Third time this shape of bug landed in a day: DRAWER_DESCS, then the
    walk's own start button, then this.
    """

    # Verbatim from the live handset.
    SPLASH = {
        "app": "com.inmyteam.inmyteam",
        "statics": [
            {"txt": "EL FUTURO de las agencias de atención domiciliaria"},
            {"txt": "Atender a los pacientes y realizar un seguimiento "
                    "del servicio"},
        ],
        "elements": [{"txt": "Comencemos"}],
    }

    def test_the_spanish_splash_wants_to_sign_in(self):
        assert macros.wants_to_sign_in(self.SPLASH) is True

    def test_the_english_splash_still_does(self):
        doc = dict(self.SPLASH, elements=[{"txt": "Let's Get Started"}],
                   statics=[{"txt": "THE FUTURE of home care agencies"}])
        assert macros.wants_to_sign_in(doc) is True

    def test_the_headline_alone_is_enough(self):
        """The button's caption has already changed once. The headline is on
        that screen either way."""
        doc = dict(self.SPLASH, elements=[{"txt": ""}])
        assert macros.wants_to_sign_in(doc) is True

    def test_the_code_screen_still_does_not(self):
        """Reaching it is the walk's destination; treating it as 'please sign
        in' would put the loop back at a screen it had arrived at."""
        doc = {"app": "com.inmyteam.inmyteam",
               "statics": [{"txt": "Introduce el código"}],
               "elements": []}
        assert macros.wants_to_sign_in(doc) is False

    def test_the_signed_in_home_does_not(self):
        doc = {"app": "com.inmyteam.inmyteam",
               "statics": [{"txt": "Visitas"}, {"txt": "Mis pacientes"}],
               "elements": [{"txt": "Mis Viajes"}]}
        assert macros.wants_to_sign_in(doc) is False

    def test_the_splash_captions_are_not_retyped(self):
        """One list, shared by the walk that presses the splash, the sign-out
        check that waits for it, and auto-auth. Retyped in three places is
        right in two of them."""
        for word in macros.SIGN_IN_START_WORDS:
            assert word.lower() in macros._IMT_LOGIN_WORDS


class TestTheNumberScreensSubmitIsActuallyNamed:
    """`Registrarse`, on a button that signs an existing caregiver in.

    The fourth English-only caption list of the day, and the one that cost
    the most: auto-auth recognised the splash, pressed it, reached the number
    screen, typed the number — and stopped one press short of the code,
    reporting "the sign-in button is not on this screen" while the button sat
    there. `by_words("Sign in", "Iniciar")` was written against an English
    handset. The Spanish build captions it "Registrarse", and the heading it
    might otherwise have caught reads "Inicie sesión…" — "Inicie", not
    "Iniciar". The list missed twice over.
    """

    # Verbatim from the live handset, in the order the tree gives them.
    NUMBER_SCREEN_WORDS = ("Inicie sesión \ncon su número de teléfono",
                           "Ingrese su número de teléfono celular",
                           "Registrarse")

    def test_the_caption_seen_on_the_live_phone_is_covered(self):
        assert any(w in "Registrarse" for w in macros.SIGN_IN_SUBMIT_WORDS), (
            f"'Registrarse' matches none of {macros.SIGN_IN_SUBMIT_WORDS}")

    def test_english_is_still_covered(self):
        assert any(w in "Sign in" for w in macros.SIGN_IN_SUBMIT_WORDS)

    def test_the_heading_is_not_what_matches(self):
        """"Inicie sesión" is a heading, not a control. If the list ever
        matched it, `by_words` would return the tightest CLICKABLE node
        containing it — which on this screen is the full-page container, and
        pressing that does nothing at all. That failure is silent: the number
        goes in and the walk simply stalls."""
        heading = self.NUMBER_SCREEN_WORDS[0]
        matches = [w for w in macros.SIGN_IN_SUBMIT_WORDS if w in heading]
        assert matches == [], f"{matches} matches the heading, not the button"

    def test_the_submit_captions_are_not_retyped(self):
        from conftest import strip_py_comments

        source = strip_py_comments(
            Path("src/apt_log/macros.py").read_text(encoding="utf-8"))
        assert source.count("SIGN_IN_SUBMIT_WORDS = (") == 1
        assert 'by_words("Sign in"' not in source

    def test_registrarse_is_tried_last(self):
        """On a screen that one day carries BOTH a submit and a separate
        sign-up link, the submit has to win. `by_words` returns on the first
        word with any hit, so order is the whole guarantee."""
        words = macros.SIGN_IN_SUBMIT_WORDS
        assert words[-1] == "Registrarse"


class TestTheAppsOwnReasonIsQuoted:
    """"the app did not ask for a code" was true, and useless.

    The walk pressed submit, no code screen came, and that sentence was the
    whole report. The app HAD answered — in a dialog, in one line: "El número
    de teléfono no está registrado". The number being typed was not the number
    the account is on, and the macro's own words never said so. It cost a live
    session to get behind a message that was already on the screen.
    """

    class _Node:
        def __init__(self, text):
            self.text = text

    class _Driver:
        def __init__(self, texts):
            self._texts = texts

        def find_elements(self, how, what):
            return [TestTheAppsOwnReasonIsQuoted._Node(t) for t in self._texts]

    # Verbatim from the live handset.
    REFUSED = ["Advertencia!",
               "El número de teléfono no esta registrado",
               "Aceptar"]

    def test_the_reason_is_quoted(self):
        said = macros._why_no_code(self._Driver(self.REFUSED))
        assert "El número de teléfono no esta registrado" in said

    def test_the_generic_sentence_survives_for_the_log(self):
        """The old wording still leads, so a reader who greps for it finds
        both the old failures and the new ones."""
        said = macros._why_no_code(self._Driver(self.REFUSED))
        assert said.startswith("the app did not ask for a code")

    def test_no_dialog_means_the_plain_sentence(self):
        """A screen that simply never changed has nothing to quote, and
        inventing a reason would be worse than admitting there isn't one."""
        said = macros._why_no_code(
            self._Driver(["Inicie sesión", "Registrarse"]))
        assert said == "the app did not ask for a code"

    def test_the_button_is_not_mistaken_for_the_reason(self):
        said = macros._why_no_code(self._Driver(self.REFUSED))
        assert "Aceptar" not in said

    def test_english_chrome_is_read_too(self):
        said = macros._why_no_code(self._Driver(
            ["Warning", "The phone number is not registered", "OK"]))
        assert "The phone number is not registered" in said

    def test_a_diagnostic_never_raises_its_own_error(self):
        """This runs on a failure path. A driver too broken to answer must
        not turn a clear failure into a confusing one."""
        class Broken:
            def find_elements(self, how, what):
                raise RuntimeError("session gone")

        assert macros._why_no_code(Broken()) == (
            "the app did not ask for a code")


class TestTheVerifyButtonIsFoundWhereItActuallyIs:
    """The locator contradicted its own docstring, and always returned None.

    `_verify_button`'s docstring said — accurately — that "the control is a
    clickable View carrying its caption in a child". The XPath beneath it then
    asked the CLICKABLE node for text it does not have. So the button was
    never found and never pressed: the walk typed the right code, waited for
    the app to stop asking, and reported "the code was typed and the app is
    still asking" with nothing having submitted it.

    It hid because None was a documented answer ("pressing Enter on the field
    submits too"), so a lookup that always failed read as a screen without a
    button. `send_keys` sends no Enter.
    """

    class _Node:
        def __init__(self, text, area, children=()):
            self.text = text
            self._area = area
            self.children = children

        @property
        def rect(self):
            return {"width": self._area, "height": 1}

        def is_displayed(self):
            return True

    class _Driver:
        """Answers the two XPath shapes this project uses, and no others.

        Deliberately literal: a fake that matches any xpath would have passed
        the broken locator too, which is how the bug reached the phone.
        """

        def __init__(self, nodes):
            self.nodes = nodes

        @staticmethod
        def _asked_for(what, text):
            """Whether the query's folded needle is in this node's text.

            `_words` folds case into the XPath with translate(), so the
            phrase reaches here lowercased and the node's text has to be
            folded to meet it — which is exactly what the real engine does.
            Still literal about everything else: a fake that matched any
            xpath would have passed the broken locator this class exists
            for.
            """
            import re

            folded = text.lower()
            tables = {macros._FOLD_FROM, macros._FOLD_TO}
            return any(n and n not in tables and n in folded
                       for n in re.findall(r'"([^"]*)"', what))

        def find_elements(self, how, what):
            hits = []
            for node in self.nodes:
                own = self._asked_for(what, node.text)
                child = any(self._asked_for(what, c.text)
                            for c in node.children)
                if own or child:
                    hits.append(node)
            return hits

    def _screen(self):
        """The live code screen: a big page root holding the heading, and a
        small clickable whose caption is a child TextView."""
        N = self._Node
        caption = N("Verificar", 1)
        button = N("", 100, children=[caption])
        root = N("", 100000, children=[N("Verifique Su Cuenta", 1), caption])
        return self._Driver([root, button])

    def test_the_button_is_found(self):
        assert macros._verify_button(self._screen()) is not None

    def test_it_is_the_button_and_not_the_page(self):
        found = macros._verify_button(self._screen())
        assert found.rect["width"] == 100, "matched the page root, not the button"

    def test_the_captions_are_cased_as_the_screen_cases_them(self):
        """`_words` does no case folding. A lowercase list here matches
        nothing on a screen that says "Verificar"."""
        assert macros._VERIFY_WORDS == ("Verificar", "Verify")

    def test_no_button_still_means_none(self):
        """A screen that genuinely has none — the caller treats that as
        'typed, now see whether it stopped asking', which is correct."""
        empty = self._Driver([])
        assert macros._verify_button(empty) is None

    def test_the_locator_does_not_ask_a_clickable_for_a_childs_text(self):
        """The shape of the original bug, guarded directly: any lookup for
        these captions must consider descendants."""
        from conftest import strip_py_comments

        source = strip_py_comments(
            Path("src/apt_log/macros.py").read_text(encoding="utf-8"))
        assert 'translate(@text,"VERIFYCA"' not in source


class TestARefusedPasswordStopsTheAutomation:
    """A cooldown is not a cap, and wrong credentials are not transient.

    Watched on the live phone: Mobile Caregiver+ refused the sign-in at
    23:20:36, auto-auth fired again unprompted at 23:20:46, was refused at
    23:21:12, fired again at 23:22:16, was refused again at 23:22:42. Three
    attempts in two minutes, while the app's own dialog said:

        "La cuenta del usuario será bloqueada después de 2 intentos."

    The ninety-second cooldown was doing exactly what it was written to do,
    and it is the wrong instrument. Retrying a password the app has already
    refused cannot succeed, and here it walks a caregiver's account into a
    lockout that stops EVV entry altogether.
    """

    REFUSAL = ("El nombre de usuario o contraseña que ingresó es incorrecto. "
               "La cuenta del usuario será bloqueada después de 2 intentos.")

    def _runner(self, tmp_path):
        return macros.Runner(status_path=tmp_path / "status.json")

    def test_the_live_dialog_is_recognised(self):
        assert macros.credentials_refused(
            {"statics": [{"txt": self.REFUSAL}]}) is True

    def test_english_is_recognised_too(self):
        assert macros.credentials_refused({"statics": [
            {"txt": "The username or password you entered is incorrect."}]})

    def test_an_ordinary_login_screen_is_not_a_refusal(self):
        assert macros.credentials_refused({"statics": [
            {"txt": "Iniciar sesión"}, {"txt": "Contraseña"}]}) is False

    def test_nothing_at_all_is_not_a_refusal(self):
        assert macros.credentials_refused(None) is False
        assert macros.credentials_refused({}) is False

    def test_a_stop_is_recorded_and_read_back(self, tmp_path):
        runner = self._runner(tmp_path)
        assert runner.auth_stopped("mobile_caregiver_pin") == {}
        runner.stop_auth("mobile_caregiver_pin", "credentials_refused")
        assert runner.auth_stopped("mobile_caregiver_pin")["why"] == \
            "credentials_refused"

    def test_it_survives_a_restart(self, tmp_path):
        """The point of writing it down. A stop that a service restart clears
        is a stop that ends at the next deploy, which is nightly."""
        self._runner(tmp_path).stop_auth("mobile_caregiver_pin", "refused")
        assert self._runner(tmp_path).auth_stopped("mobile_caregiver_pin")

    def test_it_stops_one_app_and_not_the_others(self, tmp_path):
        runner = self._runner(tmp_path)
        runner.stop_auth("mobile_caregiver_pin", "credentials_refused")
        assert runner.auth_stopped("inmyteam_login") == {}
        assert runner.auth_stopped("hhax_uma_login") == {}

    def test_there_is_no_timer_on_it(self, tmp_path):
        """Deliberately. What fixes a refused password is a person typing the
        right one; a stop that expired by itself would put the account back in
        front of the same wall at 3am with nobody watching."""
        runner = self._runner(tmp_path)
        runner.stop_auth("mobile_caregiver_pin", "credentials_refused")
        assert runner.auth_stopped("mobile_caregiver_pin")
        assert runner.resume_auth("mobile_caregiver_pin") is True
        assert runner.auth_stopped("mobile_caregiver_pin") == {}

    def test_three_failures_in_a_row_stop_it_too(self, tmp_path):
        """The belt, for a refusal worded in a way the list does not know."""
        runner = self._runner(tmp_path)
        for _ in range(macros.AUTH_MAX_TRIES):
            runner._auth_failed("mobile_caregiver_pin")
        assert runner.auth_stopped("mobile_caregiver_pin")["why"] == \
            "too_many_failures"

    def test_two_failures_do_not(self, tmp_path):
        runner = self._runner(tmp_path)
        for _ in range(macros.AUTH_MAX_TRIES - 1):
            runner._auth_failed("mobile_caregiver_pin")
        assert runner.auth_stopped("mobile_caregiver_pin") == {}

    def test_only_the_sign_in_macros_are_counted(self, tmp_path):
        """A failing Refresh is somebody's bad afternoon, not an account
        walking toward a lockout."""
        runner = self._runner(tmp_path)
        for _ in range(macros.AUTH_MAX_TRIES + 2):
            runner._auth_failed("open_mobile_caregiver")
        assert runner.auth_stopped("open_mobile_caregiver") == {}

    def test_the_cap_counts_macros_that_type_credentials(self):
        for name in macros.AUTH_MACROS:
            assert name in macros.MACROS, name

    def test_a_success_clears_the_count(self):
        """Three failures in a row is the signal. Three failures spread over
        a fortnight of successes is not, and a counter that never reset would
        eventually stop a working app for having had a bad week."""
        from conftest import strip_py_comments

        source = strip_py_comments(
            Path("src/apt_log/macros.py").read_text(encoding="utf-8"))
        body = source.split("def execute(", 1)[1]
        assert 'self._auth_fails.pop(name, None)' in body


class TestTheGateHonoursTheStop:
    """A stop that nothing consults is not a stop.

    Written after an injection test removed the check from
    `maybe_auto_auth` and the whole suite still passed: everything about
    recording, persisting and clearing a stop was covered, and the one
    behaviour the feature exists for — the gate refusing to fire — was not.
    """

    def _doc(self, tmp_path, app="com.hhaexchange.uma", screen="login",
             words=()):
        import datetime as dt

        path = tmp_path / "screen.json"
        path.write_text(json.dumps({
            "app": app, "screen": screen, "blocked": "",
            "statics": [{"txt": w} for w in words],
            "at": dt.datetime.now().isoformat()}))
        return path

    def _runner(self, tmp_path):
        from apt_log.secrets import (UMA_PASSWORD, UMA_USERNAME,
                                     MemorySecretProvider)

        (tmp_path / "viewers.json").write_text(json.dumps({"n": 1}))
        return macros.Runner(
            tmp_path / "req.json", tmp_path / "status.json",
            screen_path=tmp_path / "screen.json",
            viewers_path=tmp_path / "viewers.json",
            secrets=MemorySecretProvider(**{UMA_USERNAME: "u",
                                            UMA_PASSWORD: "p"}))

    def test_a_stopped_app_does_not_sign_in(self, tmp_path):
        """The whole feature. Every attempt past a refusal costs one of the
        two the app said were left."""
        self._doc(tmp_path)
        runner = self._runner(tmp_path)
        runner.stop_auth("hhax_uma_login", "credentials_refused")
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()

    def test_it_signs_in_again_once_the_stop_is_cleared(self, tmp_path):
        self._doc(tmp_path)
        runner = self._runner(tmp_path)
        runner.stop_auth("hhax_uma_login", "credentials_refused")
        runner.resume_auth("hhax_uma_login")
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is True
        execute.assert_called_once()

    def test_a_refusal_on_screen_stops_it_there_and_then(self, tmp_path):
        """The dialog is up and there is no ambiguity about why. Standing
        down at that moment is what keeps the next attempt from happening at
        all."""
        self._doc(tmp_path, words=(
            "El nombre de usuario o contraseña que ingresó es incorrecto.",))
        runner = self._runner(tmp_path)
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is False
        execute.assert_not_called()
        assert runner.auth_stopped("hhax_uma_login")["why"] == \
            "credentials_refused"

    def test_stopping_one_app_leaves_another_signing_in(self, tmp_path):
        """Mobile Caregiver+ being stopped must not park HHAeXchange+ — the
        exact shape of the bug the per-macro cooldown was written for."""
        self._doc(tmp_path)
        runner = self._runner(tmp_path)
        runner.stop_auth("mobile_caregiver_pin", "credentials_refused")
        with patch.object(runner, "execute") as execute:
            assert runner.maybe_auto_auth() is True
        assert execute.call_args.args[0] == "hhax_uma_login"


class TestTheDayMobileCaregiverWillNotVouchFor:
    """MOBILE CAREGIVER+ NEVER SAYS "not today", and the guard assumed it did.

    Walked live on 2026-08-29: a visit EIGHT DAYS away was opened and it
    offered `Comenzar Visita` exactly as today's would, with no refusal
    wording anywhere on the page. `_says_not_today` matched nothing, returned
    False, and the day check waved it through — so the one guard standing
    between the scheduler and a check-in against the wrong visit was, for
    this app, a guard that always passed.

    The app does know which day a visit is for. It prints it, in its own
    sentence, on the row and on the detail alike.
    """

    SENTENCE = ("La visita está programada para [UN PACIENTE] en {weekday}, "
                "{day} de {month} de {year} de 9:00 AM a 12:00 PM y su estado "
                "es Sin empezar")
    MC = "com.tellus.evv.v2"

    def _driver(self, page):
        driver = MagicMock()
        driver.page_source = page
        return driver

    def _page_for(self, when):
        months = ("enero", "febrero", "marzo", "abril", "mayo", "junio",
                  "julio", "agosto", "septiembre", "octubre", "noviembre",
                  "diciembre")
        return self.SENTENCE.format(weekday="sábado", day=when.day,
                                    month=months[when.month - 1],
                                    year=when.year)

    def test_a_visit_for_another_day_is_refused(self):
        """The live case: eight days out, and the app happy to start it."""
        from datetime import date, timedelta

        later = date.today() + timedelta(days=8)
        driver = self._driver(self._page_for(later))
        assert macros._says_not_today(driver, self.MC) is True

    def test_todays_visit_is_allowed(self):
        from datetime import date

        driver = self._driver(self._page_for(date.today()))
        assert macros._says_not_today(driver, self.MC) is False

    def test_yesterdays_visit_is_refused(self):
        """The near miss matters more than the far one: a visit a day old is
        the one somebody could plausibly open by hand and leave open."""
        from datetime import date, timedelta

        driver = self._driver(self._page_for(date.today() - timedelta(days=1)))
        assert macros._says_not_today(driver, self.MC) is True

    def test_a_page_with_no_date_falls_back_to_the_wording(self):
        """The honest answer for the apps that DO say it, and for a page of
        this app's that carries no date at all."""
        driver = self._driver("no está programada para hoy")
        assert macros._says_not_today(driver, self.MC) is True
        assert macros._says_not_today(self._driver("nothing here"),
                                      self.MC) is False

    def test_the_other_apps_are_untouched(self):
        """They say it in words, and those words still decide."""
        driver = self._driver("This visit is not scheduled for today")
        assert macros._says_not_today(driver, "com.inmyteam.inmyteam") is True
        assert macros._says_not_today(
            self._driver("a perfectly ordinary visit"),
            "com.inmyteam.inmyteam") is False

    def test_the_date_is_read_from_the_apps_own_sentence(self):
        from datetime import date

        assert macros._mc_scheduled_date(
            "en domingo, 6 de septiembre de 2026") == date(2026, 9, 6)
        assert macros._mc_scheduled_date("no date here at all") is None


class TestOpeningTodayDoesNotLookLikeLeaving:
    """"Expand the patient cards for today before we consider the page
    loaded" — asked for repeatedly, and today's SECOND patient was never
    opened on any walk.

    The guard after a fold tap reused `_page_folds`, which demands a RUN of
    date headers because its real job is "may I trust a row tap on this
    page at all". Opening a card pushes the rest of the week down, and at
    density 300 that put the third date header off the viewport — so the
    guard read its own success as a navigation, gave up, and left the rest
    of today folded.
    """

    def _dates(self, n):
        return [{"cls": "TextView", "txt": f"agosto {20 + i}, 2026",
                 "b": [9, 347 + i * 300, 98, 363 + i * 300]} for i in range(n)]

    def test_one_date_is_enough_to_say_we_are_still_here(self):
        """A card that grew can push every other day off the screen, and the
        page is still the schedule."""
        assert macros._still_the_schedule(self._dates(1)) is True

    def test_a_page_with_no_dates_at_all_is_somewhere_else(self):
        """A visit detail carries none — that is what going somewhere looks
        like."""
        assert macros._still_the_schedule(
            [{"cls": "TextView", "txt": "Detalles de la visita",
              "b": [0, 0, 10, 10]}]) is False

    def test_the_stricter_test_still_guards_the_first_tap(self):
        """The two ask different questions and must keep different answers:
        one date is still not a page to go tapping rows on."""
        assert macros._page_folds(self._dates(1)) is False
        assert macros._page_folds(self._dates(3)) is True

    def test_every_folded_card_in_today_is_opened(self, tmp_path, monkeypatch):
        """The whole point: two patients today, both opened before anything
        is captured.

        The fake grows when a card opens, and the viewport does not — which
        is the real mechanism. At density 300 the third date header went off
        the bottom the moment today's first visit expanded.
        """
        monkeypatch.setattr(macros, "STITCH_DIR", tmp_path / "stitched")
        VIEW, GROW = 1600, 600

        def page(folded):
            opened = 2 - len(folded)
            out = ('<node class="android.widget.TextView" '
                   'text="agosto 29, 2026 (Hoy)" clickable="false" '
                   'bounds="[9,300][98,316]"/>')
            for i in range(2):
                y = 401 + i * 120
                out += (f'<node class="android.view.View" clickable="true" '
                        f'bounds="[25,{y}][700,{y + 32}]"/>'
                        f'<node class="android.widget.TextView" '
                        f'text="PACIENTE {i}" clickable="false" '
                        f'bounds="[25,{y}][142,{y + 16}]"/>')
                shut = i in folded
                out += ('<node class="android.widget.TextView" text="\uf054" '
                        f'clickable="false" bounds="[694,{y + 3}][700,{y + 14}]"/>'
                        if shut else
                        '<node class="android.widget.TextView" text="\uf054" '
                        f'clickable="false" bounds="[692,{y + 6}][703,{y + 12}]"/>')
            # The days after today, shoved down by whatever has opened, and
            # gone from the tree once they leave the screen.
            for n, label in enumerate(("agosto 31, 2026", "septiembre 1, 2026")):
                y = 700 + n * 300 + opened * GROW
                if y < VIEW:
                    out += ('<node class="android.widget.TextView" '
                            f'text="{label}" clickable="false" '
                            f'bounds="[9,{y}][98,{y + 16}]"/>')
            return out

        state = {"folded": {0, 1}}
        driver = MagicMock()
        driver.get_window_size.return_value = {"width": 720, "height": VIEW}
        driver.current_package = "com.hhaexchange.uma"
        driver.current_activity = ".HomeActivity"
        type(driver).page_source = property(lambda _s: page(state["folded"]))

        def tap(_x, y):
            state["folded"] = {i for i in state["folded"]
                               if not (401 + i * 120 <= y <= 433 + i * 120)}
        with patch("apt_log.macros.time.sleep"), fast_clock(), \
             patch("apt_log.macros._tap_xy", side_effect=tap) as tapped:
            macros._stitch_walk(driver, assume_top=True)
        assert tapped.call_count == 2, "the second patient was left folded"
        assert state["folded"] == set()


class TestTodayStaysOpenUntilSheClosesIt:
    """"Expand the patient cards for today before we consider the page
    loaded" — it held for exactly one walk and the next one undid it.

    Expansion runs only on a fresh entry, and rightly: a re-scan that
    reopened a card SHE closed would be the phone fighting her hand. But the
    periodic re-walk of the same page then republished today COLLAPSED over
    the document that had it open, because this app forgets an opened card.

    The rule can be honoured exactly rather than approximately, because taps
    are observable: if today's cards are shut again and nothing has been
    sent to the phone since this walker opened them, the app forgot them and
    nobody closed them.
    """

    UMA = "com.hhaexchange.uma"
    DAYS = [{"cls": "TextView", "txt": f"agosto {29 + i}, 2026" + (
        " (Hoy)" if i == 0 else ""), "b": [24, 245 + i * 400, 553, 313 + i * 400]}
        for i in range(3)]
    SHUT = [{"cls": "TextView", "txt": "",
             "b": [1043, 259, 1056, 280]}]

    # The row the chevron sits in: full width, enclosing it vertically.
    ROW = [{"cls": "View", "rid": "", "b": [31, 256, 1056, 318]}]

    def _runner(self, tmp_path, statics):
        viewers = tmp_path / "viewers.json"
        viewers.write_text(json.dumps({"n": 1}), encoding="utf-8")
        doc = tmp_path / "screen.json"
        doc.write_text(json.dumps({
            "id": "f1", "app": self.UMA, "screen": "home", "blocked": "",
            "activity": "homeactivity", "scrollable": True, "full": False,
            "size": [1080, 2340], "elements": self.ROW,
            "statics": statics,
        }), encoding="utf-8")
        return macros.Runner(status_path=tmp_path / "status.json",
                             screen_path=doc, viewers_path=viewers)

    @staticmethod
    @contextmanager
    def _fresh_clock():
        """The record of when today's cards were last opened is module-level
        — one clock for the walker and the Rescan button both — so a test
        starts it from nothing and leaves it that way."""
        was = macros._FOLDS_OPENED_AT[0]
        macros._FOLDS_OPENED_AT[0] = 0.0
        try:
            yield
        finally:
            macros._FOLDS_OPENED_AT[0] = was

    @staticmethod
    def _stub_walk(seen):
        """Stand in for the walk, stamping the shared clock exactly as the
        real one does when it takes the licence to unfold."""
        def walk(_d, assume_top=False, expand=None):
            want = assume_top if expand is None else expand
            seen.setdefault("top", assume_top)
            seen.setdefault("expand", want)
            if want:
                macros._FOLDS_OPENED_AT[0] = time.time()
            return True
        return walk

    def _walk(self, runner):
        """Run one look and report whether it was allowed to expand."""
        seen = {}

        def run(fn):
            fn(MagicMock())
            return True

        with patch("apt_log.resident.run", side_effect=run), \
             patch.object(macros, "_stitch_walk",
                          side_effect=self._stub_walk(seen)):
            runner.maybe_stitch()
        return seen.get("top")

    def test_the_first_look_at_a_page_expands(self, tmp_path):
        with self._fresh_clock():
            runner = self._runner(tmp_path, self.DAYS + self.SHUT)
            assert self._walk(runner) is True

    def test_a_card_the_app_forgot_is_opened_again(self, tmp_path):
        """Same page, cards shut again, and nothing was sent to the phone in
        between — so nobody closed them."""
        with self._fresh_clock():
            runner = self._runner(tmp_path, self.DAYS + self.SHUT)
            assert self._walk(runner) is True
            runner._stitch_next_at = None      # let the next look through
            assert self._walk(runner) is True

    def test_a_card_she_closed_is_left_closed(self, tmp_path):
        """One tap of hers and this stops claiming to know. The poke file is
        the record of something being sent to the phone."""
        from apt_log import feed as feed_mod

        with self._fresh_clock():
            runner = self._runner(tmp_path, self.DAYS + self.SHUT)
            assert self._walk(runner) is True
            poke = tmp_path / feed_mod.POKE_NAME
            poke.write_text("touched", encoding="utf-8")
            runner._stitch_next_at = None
            # Her tap lands after ours.
            macros._FOLDS_OPENED_AT[0] -= 60
            # Either it does not walk at all, or it walks without licence to
            # open anything. What it must never do is reopen her card.
            assert self._walk(runner) is not True

    def test_a_page_with_nothing_shut_is_not_rewalked_for_folds(self, tmp_path):
        """Nothing to reopen is not a reason to walk again."""
        with self._fresh_clock():
            runner = self._runner(tmp_path, self.DAYS)
            assert self._walk(runner) is True
            runner._stitch_next_at = None
            assert self._walk(runner) is not True


class TestRescanReadsTodayOpenToo:
    """Rescan means "what I am looking at is not what the phone is showing".

    It threw away the stitched page and walked again with the default — no
    expansion — so pressing it on the schedule rebuilt today COLLAPSED,
    every time. The walker had already been fixed not to do that; the
    button was a second door onto the same fault.
    """

    def _rescan(self):
        seen = {}

        def walk(_d, assume_top=False, expand=None):
            seen["top"] = assume_top
            seen["expand"] = expand
            return True

        with patch.object(macros, "_stitch_walk", side_effect=walk), \
             patch.object(macros, "_forget_stitched"), \
             patch.object(macros, "_front_package", return_value="uma"):
            macros._rescan(MagicMock(), lambda _s: None)
        return seen

    def test_it_opens_today(self, tmp_path, monkeypatch):
        """Nothing sent to the phone since we last opened them."""
        monkeypatch.setattr(macros, "_last_tap_at", lambda: 100.0)
        was = macros._FOLDS_OPENED_AT[0]
        macros._FOLDS_OPENED_AT[0] = 200.0
        try:
            assert self._rescan()["expand"] is True
        finally:
            macros._FOLDS_OPENED_AT[0] = was

    def test_it_leaves_a_card_she_closed_alone(self, monkeypatch):
        """Her tap is newer than our last opening: her hand wins, even here."""
        monkeypatch.setattr(macros, "_last_tap_at", lambda: 300.0)
        was = macros._FOLDS_OPENED_AT[0]
        macros._FOLDS_OPENED_AT[0] = 200.0
        try:
            assert self._rescan()["expand"] is False
        finally:
            macros._FOLDS_OPENED_AT[0] = was

    def test_with_no_record_at_all_it_still_opens_today(self, monkeypatch):
        """A restart leaves no baseline. The button was pressed by a person
        asking for the page to be read again, and reading it again includes
        today — refusing made Rescan reliably wrong instead of rarely."""
        monkeypatch.setattr(macros, "_last_tap_at", lambda: 300.0)
        was = macros._FOLDS_OPENED_AT[0]
        macros._FOLDS_OPENED_AT[0] = 0.0
        try:
            assert self._rescan()["expand"] is True
        finally:
            macros._FOLDS_OPENED_AT[0] = was

    def test_it_still_probes_for_the_top(self):
        """Unfolding and scrolling are separate questions: the page may have
        been left scrolled, so the probe is still paid."""
        assert self._rescan()["top"] is False


class TestTheSessionExpiryNotice:
    """The lock behind the lock. When the server session lapses this app
    raises "Sesión caducada / Su sesión ha caducado, por favor vuelva a
    iniciar sesión." over its own form, and while that is up the keypad is
    not drawn — so the sign-in macro went looking for it, found "0 of 10
    keys" and failed. Three failures latched automatic sign-in off, and
    nothing in the portal said so.
    """

    def test_the_macro_answers_the_notice_before_reading_the_lock(self):
        src = (Path(__file__).resolve().parents[1]
               / "src/apt_log/macros.py").read_text(encoding="utf-8")
        # The function itself, not a fixed number of characters: a 2600-char
        # window silently stopped covering `on_pin_screen` the moment the
        # docstring grew, and the test failed for a reason that had nothing
        # to do with what it is checking.
        i = src.index("def _mobile_caregiver_pin")
        head = src[i:].split("\ndef ", 1)[0]
        assert "_dismiss_session_notice(driver)" in head
        # Before either lock is examined, or it is answering a screen it
        # cannot see.
        assert (head.index("_dismiss_session_notice(driver)")
                < head.index("def on_pin_screen"))

    # ------------------------------------------------------------ driven
    # THE FIX SHIPPED AND THE BUG CAME BACK ANYWAY, because every test above
    # reads the source. On 1 Sep the notice sat on the phone for half an
    # hour with automatic sign-in latched off, and the reason was inside the
    # fix: it asked `_words` whether the notice was up, and `_words` only
    # ever looks at clickable nodes. Read off the live dialog — the whole of
    # it, seventeen nodes:
    #
    #   TextView  clickable=false  alertTitle  "Sesión caducada"
    #   TextView  clickable=false  message     "Su sesión ha caducado…"
    #   Button    clickable=true   button1     "OK"
    #
    # These drive the function against that, so a detector that cannot see
    # plain text fails here instead of on the phone.

    class Pressable:
        def __init__(self):
            self.pressed = False

        def click(self):
            self.pressed = True

    class Phone:
        """A driver whose words are where the real dialog's words are."""

        def __init__(self, source):
            self.page_source = source

    LIVE_DIALOG = (
        '<android.widget.TextView resource-id="android:id/alertTitle" '
        'clickable="false" text="Sesión caducada"/>'
        '<android.widget.TextView resource-id="android:id/message" '
        'clickable="false" text="Su sesión ha caducado, por favor vuelva a '
        'iniciar sesión."/>'
        '<android.widget.Button resource-id="android:id/button1" '
        'clickable="true" text="OK"/>')

    def _driven(self, source, monkeypatch, *, ok=True):
        """Run the dismissal with `_words` behaving as it does on a phone:
        it finds the OK button, and it cannot see the notice's own words
        because they are not on a clickable node."""
        import apt_log.macros as macros_mod

        button = self.Pressable()

        def only_clickables(driver, *words):
            if ok and set(w.lower() for w in words) & {"ok", "aceptar",
                                                       "continuar"}:
                return button
            return None

        monkeypatch.setattr(macros_mod, "_words", only_clickables)
        monkeypatch.setattr(macros_mod.time, "sleep", lambda *_: None)
        answered = macros_mod._dismiss_session_notice(self.Phone(source))
        return answered, button

    def test_it_answers_the_dialog_the_phone_actually_draws(self, monkeypatch):
        answered, button = self._driven(self.LIVE_DIALOG, monkeypatch)
        assert answered is True
        assert button.pressed is True

    def test_it_presses_only_a_dialog_about_the_session(self, monkeypatch):
        """A dialog on this phone can just as easily be a warning about a
        VISIT — inMyTeam raises one for a check-in outside its window — and
        an automatic OK on whatever is in front is how a machine agrees to
        something nobody read."""
        warning = (
            '<android.widget.TextView clickable="false" text="Warning!"/>'
            '<android.widget.TextView clickable="false" text="Invalid time"/>'
            '<android.widget.Button clickable="true" text="OK"/>')
        answered, button = self._driven(warning, monkeypatch)
        assert answered is False
        assert button.pressed is False

    def test_a_notice_with_no_button_it_knows_is_left_alone(self, monkeypatch):
        answered, button = self._driven(self.LIVE_DIALOG, monkeypatch, ok=False)
        assert answered is False
        assert button.pressed is False

    def test_it_never_raises(self, monkeypatch):
        """It runs before the macro knows what it is facing; a failure here
        must leave the caller exactly where it would have been."""
        import apt_log.macros as macros_mod

        class Broken:
            @property
            def page_source(self):
                raise RuntimeError("the session went away")

        monkeypatch.setattr(macros_mod, "_words",
                            lambda *a, **k: (_ for _ in ()).throw(
                                RuntimeError("no")))
        assert macros_mod._dismiss_session_notice(Broken()) is False

    def test_the_keypad_wait_answers_a_notice_that_arrives_late(self):
        """Answering it once on the way in is not enough: the dialog is
        raised by the server refusing a call, which lands a beat behind the
        activity. The keypad is what is being waited for, so the wait is
        where the covering has to be noticed."""
        src = (Path(__file__).resolve().parents[1]
               / "src/apt_log/macros.py").read_text(encoding="utf-8")
        i = src.index("def keypad_ready")
        body = src[i:i + 1400]
        assert "_dismiss_session_notice(driver)" in body
        # And only when there is nothing to press, so a drawn keypad costs
        # nothing extra.
        assert "if not keys and _dismiss_session_notice(driver):" in body

    def test_the_detector_reads_the_page_not_the_controls(self):
        """`_words` is for finding CONTROLS. The notice is text."""
        src = (Path(__file__).resolve().parents[1]
               / "src/apt_log/macros.py").read_text(encoding="utf-8")
        i = src.index("def _session_notice_up")
        body = src[i:].split("\ndef ", 1)[0]
        assert "page_source" in body
        assert "SESSION_LAPSED_WORDS" in body
        assert "_words(" not in body


class TestTheSignInWalkStaysOffALiveSession:
    """Live, on a Sunday morning, mid-visit. She pressed the inMyTeam tile;
    the tile runs the sign-in walk; the app was already signed in. The walk's
    only test for "not the sign-in screen" was "no EditText" — and a
    signed-in app has EditTexts: a search box on the patients list, "Nota
    adicional" on a check-out sheet.

    So it found a box that was not the number box and tried to put the
    account number in it. The element refused — "Cannot set the element to
    ...; did you interact with the correct element?" — and that refusal is
    the only reason the account number did not land in a patient's visit
    note. Three of those latched automatic sign-in off, silently.
    """

    def _src(self):
        return (Path(__file__).resolve().parents[1]
                / "src/apt_log/macros.py").read_text(encoding="utf-8")

    GUARD = "if not _asks_for_a_number(driver)"

    def _phrase_table(self, src):
        """Just the phrases in SIGN_IN_NUMBER_WORDS — the opening bracket to
        its own close, so the comment on whatever is declared next cannot
        wander in."""
        start = src.index("(", src.index("SIGN_IN_NUMBER_WORDS"))
        return src[start:src.index(")", start)]

    def test_the_screen_must_say_what_it_is_before_anything_is_typed(self):
        src = self._src()
        i = src.index("def _inmyteam_walk")
        body = src[i:]
        guard = body.index(self.GUARD)
        typed = body.index("box.send_keys(number)")
        assert guard < typed, "the number goes in before the screen is checked"

    def test_it_wants_the_prompt_and_the_submit(self):
        """Either alone is weak. A page could carry one; a sign-in screen
        carries both."""
        src = self._src()
        i = src.index(self.GUARD)
        guard = src[i:src.index("return", i)]
        assert "SIGN_IN_SUBMIT_WORDS" in guard

    def test_a_live_session_is_not_an_error(self):
        """Arriving to find the session alive is the ordinary outcome of
        pressing a tile — the walk's own docstring promises it. It only
        needed detecting."""
        src = self._src()
        i = src.index(self.GUARD)
        guard = src[i:src.index("return", i) + len("return")]
        assert 'report("macro.step.finished")' in guard
        assert "raise" not in guard

    def test_the_prompt_words_cover_both_languages(self):
        src = self._src()
        block = self._phrase_table(src)
        assert any("teléfono" in w or "telefono" in w
                   for w in block.splitlines()[1:])
        assert "phone number" in block

    def test_a_patients_own_phone_number_is_not_a_sign_in_screen(self):
        """Found by reading the app's own resources rather than by guessing.

        "Phone Number" / "Número de teléfono" are ordinary FIELD LABELS in
        this app and a patient's number is on their page — so a guard that
        matched the bare words would fire on a patient page. It needs the
        whole sentence only the sign-in screen says."""
        driver = MagicMock()
        driver.page_source = (
            '<node text="A PATIENT"/><node text="Número de teléfono"/>'
            '<node text="Iniciar Visita"/>'
            '<node class="android.widget.EditText"/>')
        assert macros._asks_for_a_number(driver) is False

    def test_the_submit_half_alone_cannot_carry_the_guard(self):
        """"Iniciar Visita" is a real caption in this app, and
        SIGN_IN_SUBMIT_WORDS carries "Iniciar" — so the submit half matches
        on an ordinary visit page. The prompt half is what has to be
        unambiguous, and this pins that it is a whole sentence."""
        src = self._src()
        block = self._phrase_table(src)
        phrases = re.findall(r'"([^"]+)"', block)
        assert phrases, "no phrases found"
        for phrase in phrases:
            assert len(phrase.split()) >= 4, (
                f"{phrase!r} is short enough to appear as a field label")

    def test_the_phrases_are_lowercase_because_the_page_is_folded_down(self):
        """`_asks_for_a_number` lowercases the page and compares directly, so
        a capital in the table would never match anything."""
        src = self._src()
        block = self._phrase_table(src)
        for phrase in re.findall(r'"([^"]+)"', block):
            assert phrase == phrase.lower(), phrase

    def test_the_real_number_screen_still_passes_in_either_language(self):
        """The captions this app actually ships, off its own resources."""
        for caption in ("Ingrese su número de teléfono celular",
                        "Enter your cell phone number",
                        "Sign in with your phone number"):
            driver = MagicMock()
            driver.page_source = (f'<node text="{caption}"/>'
                                  '<node class="android.widget.EditText"/>')
            assert macros._asks_for_a_number(driver) is True, caption

    def test_the_prompt_is_read_off_the_page_not_off_a_clickable(self):
        """The prompt is a caption — a label above the box, or the box's own
        hint. Nothing promises it sits inside a tappable node, and a test
        that needs it to would go quiet the day the app moves it."""
        driver = MagicMock()
        driver.page_source = ('<node text="Ingrese su número de teléfono '
                              'celular"/><node class="android.widget.EditText"/>')
        driver.find_elements.return_value = []
        assert macros._asks_for_a_number(driver) is True

    def test_a_signed_in_page_with_a_box_does_not_look_like_the_number_screen(
            self):
        """The live one: a check-out sheet's "Nota adicional" is an EditText
        on a page that never asks for a number."""
        driver = MagicMock()
        driver.page_source = ('<node text="Nota adicional"/>'
                              '<node class="android.widget.EditText"/>')
        assert macros._asks_for_a_number(driver) is False

    def test_an_unreadable_page_is_not_the_number_screen(self):
        driver = MagicMock()
        type(driver).page_source = PropertyMock(side_effect=Exception("boom"))
        assert macros._asks_for_a_number(driver) is False

    def test_the_tile_over_a_live_session_types_nothing_at_all(self):
        """The incident itself, driven end to end: a signed-in app with a box
        on it, and the tile pressed. Nothing may be typed, and it is not a
        failure — three "failures" are what latched sign-in off silently."""
        import itertools

        from apt_log.secrets import INMYTEAM_PHONE, MemorySecretProvider

        typed, steps = [], []
        box = MagicMock()
        box.is_displayed.return_value = True
        box.send_keys.side_effect = typed.append
        tappable = MagicMock()
        tappable.is_displayed.return_value = True
        tappable.rect = {"x": 0, "y": 0, "width": 300, "height": 60}

        driver = MagicMock()
        driver.current_activity = "com.inmyteam.inmyteam.MainActivity"
        driver.current_package = "com.inmyteam.inmyteam"
        # A check-out sheet: a note box, a couple of controls, and not one
        # word about a phone number.
        driver.page_source = ('<node text="Nota adicional"/>'
                              '<node text="Guardar"/>'
                              '<node class="android.widget.EditText"/>')

        def find_elements(_by, selector):
            if "EditText" in selector:
                return [box]
            return [tappable, tappable]

        driver.find_elements.side_effect = find_elements
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=MemorySecretProvider(
                       **{INMYTEAM_PHONE: "3055550123"})), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            macros.MACROS["inmyteam_login"].run(driver, steps.append)

        assert typed == []
        box.clear.assert_not_called()
        assert "macro.step.signing_in" not in steps


class TestTheClockRules:
    """The phone's clock can be moved from the front page now, and every app
    stamps records with it. So the opens have rules, and the rules live in
    the runner — the one place every open passes through — rather than on
    the page that asks.
    """

    def _quiet(self, monkeypatch, front="com.tellus.evv.v2", unlocked=True):
        stopped, launched = [], []
        # Moving the clock is OFF by default now (prefs.clock_unlocked), so
        # every test that moves it says so. The tests for the lock itself
        # pass unlocked=False.
        from apt_log import prefs

        monkeypatch.setattr(prefs, "clock_unlocked",
                            lambda *a, **k: unlocked)
        monkeypatch.setattr(macros, "_force_stop", stopped.append)
        monkeypatch.setattr(macros, "_forget_stitched", lambda _p: None)
        monkeypatch.setattr(macros, "wake_display", lambda: None)
        monkeypatch.setattr(macros.time, "sleep", lambda _s: None)
        monkeypatch.setattr(macros, "_front_package", lambda: front)
        from apt_log import feed as feed_mod

        monkeypatch.setattr(feed_mod, "_adb",
                            lambda args, *a, **k: launched.append(args))
        macros._clock_dirty.clear()
        return stopped, launched

    def test_exchange_and_inmyteam_never_open_on_a_hand_set_clock(self, monkeypatch):
        from apt_log.ui import phonesettings

        stopped, _ = self._quiet(monkeypatch)
        resets = []
        monkeypatch.setattr(phonesettings, "clock_state",
                            lambda fresh=False: {"ok": True, "auto": False,
                                                 "auto_zone": True})
        monkeypatch.setattr(phonesettings, "reset_clock",
                            lambda: resets.append(True))
        steps = []
        for name, package in (("hhax_uma_login", "com.hhaexchange.uma"),
                              ("open_inmyteam", "com.inmyteam.inmyteam")):
            stopped.clear()
            macros._clock_gate(name, steps.append)
            assert package in stopped, "cold, so it reads the network's clock"
        assert resets == [True, True]
        assert "macro.step.clock_reset" in steps

    def test_a_phone_already_on_automatic_is_left_alone(self, monkeypatch):
        from apt_log.ui import phonesettings

        stopped, _ = self._quiet(monkeypatch)
        monkeypatch.setattr(phonesettings, "clock_state",
                            lambda fresh=False: {"ok": True, "auto": True,
                                                 "auto_zone": True})
        monkeypatch.setattr(phonesettings, "reset_clock",
                            lambda: (_ for _ in ()).throw(AssertionError("reset")))
        macros._clock_gate("open_hhax_uma", lambda _k: None)
        assert stopped == []

    def test_any_care_app_left_closed_by_a_change_opens_cold(self, monkeypatch):
        """The mark is set on all four now, so it has to be READ on all
        four. It was only ever consumed for Mobile Caregiver+, which made
        it a note nothing acted on for the other three."""
        from apt_log.ui import phonesettings

        stopped, _ = self._quiet(monkeypatch)
        monkeypatch.setattr(phonesettings, "clock_state",
                            lambda fresh=False: {"ok": True, "auto": True,
                                                 "auto_zone": True})
        macros._clock_dirty["com.inmyteam.inmyteam"] = True
        steps = []
        macros._clock_gate("open_inmyteam", steps.append)
        assert stopped == ["com.inmyteam.inmyteam"]
        assert "macro.step.clock_restart" in steps
        assert "com.inmyteam.inmyteam" not in macros._clock_dirty

    def test_an_app_the_reset_just_stopped_is_not_stopped_twice(self, monkeypatch):
        """The reset branch above already closed it. Popping the mark there
        keeps the macro from reporting a restart it did not do."""
        from apt_log.ui import phonesettings

        stopped, _ = self._quiet(monkeypatch)
        monkeypatch.setattr(phonesettings, "clock_state",
                            lambda fresh=False: {"ok": True, "auto": False,
                                                 "auto_zone": True})
        monkeypatch.setattr(phonesettings, "reset_clock", lambda: None)
        macros._clock_dirty["com.inmyteam.inmyteam"] = True
        steps = []
        macros._clock_gate("open_inmyteam", steps.append)
        assert stopped == ["com.inmyteam.inmyteam"], "stopped more than once"
        assert "macro.step.clock_restart" not in steps

    def test_a_phone_that_will_not_say_is_not_a_reason_to_refuse(self, monkeypatch):
        from apt_log.ui import phonesettings

        stopped, _ = self._quiet(monkeypatch)
        monkeypatch.setattr(phonesettings, "clock_state",
                            lambda fresh=False: {"ok": False, "auto": None})
        macros._clock_gate("inmyteam_login", lambda _k: None)
        assert stopped == []

    def test_mobile_caregiver_bypasses_the_reset_but_restarts_after_a_change(self, monkeypatch):
        from apt_log.ui import phonesettings

        stopped, _ = self._quiet(monkeypatch)
        monkeypatch.setattr(phonesettings, "clock_state",
                            lambda fresh=False: {"ok": True, "auto": False,
                                                 "auto_zone": False})
        monkeypatch.setattr(phonesettings, "reset_clock",
                            lambda: (_ for _ in ()).throw(AssertionError("reset")))
        # Nothing changed: nothing to do, hand-set clock or not.
        macros._clock_gate("mobile_caregiver_pin", lambda _k: None)
        assert stopped == []
        # A change happened and the app was not reopened: the next open is cold.
        macros._clock_dirty["com.tellus.evv.v2"] = True
        macros._clock_gate("open_mobile_caregiver", lambda _k: None)
        assert stopped == ["com.tellus.evv.v2"]
        assert "com.tellus.evv.v2" not in macros._clock_dirty

    def test_landing_relaunches_once_then_refuses(self, monkeypatch):
        """"Opened" must mean landed: the app the front end asked for is
        the app in front, or the macro fails where she can see it."""
        _, launched = self._quiet(monkeypatch, front="com.android.launcher3")
        with pytest.raises(RuntimeError):
            with patch.object(macros.time, "monotonic",
                              side_effect=[i * 0.5 for i in range(400)]):
                macros._land_check("open_hhax_uma", lambda _k: None)
        assert launched and launched[0][1:3] == ["monkey", "-p"]
        assert "com.hhaexchange.uma" in launched[0]

    def test_landing_is_satisfied_by_the_right_app_and_skips_when_unreadable(self, monkeypatch):
        _, launched = self._quiet(monkeypatch, front="com.hhaexchange.uma")
        macros._land_check("open_hhax_uma", lambda _k: None)
        assert launched == []
        _, launched = self._quiet(monkeypatch, front="")
        macros._land_check("open_hhax_uma", lambda _k: None)
        assert launched == [], "no reading is not evidence of the wrong app"

    def test_the_rules_do_not_touch_other_macros(self, monkeypatch):
        stopped, launched = self._quiet(monkeypatch, front="com.wrong.app")
        macros._clock_gate("read_page", lambda _k: None)
        macros._land_check("read_page", lambda _k: None)
        assert stopped == [] and launched == []

    def test_the_runner_wraps_every_run_in_the_rules(self, tmp_path, monkeypatch):
        seen = []
        monkeypatch.setattr(macros, "_clock_gate",
                            lambda name, report: seen.append(("gate", name)))
        monkeypatch.setattr(macros, "_land_check",
                            lambda name, report: seen.append(("land", name)))
        runner = macros.Runner(tmp_path / "req.json", tmp_path / "status.json")
        with patch("apt_log.resident.run", lambda work: work(MagicMock())), \
             patch.object(macros.MACROS["read_page"], "run", lambda d, r: seen.append(("run", "read_page"))):
            status = runner.execute("read_page", "rid")
        assert status.state == "done"
        assert seen == [("gate", "read_page"), ("run", "read_page"),
                        ("land", "read_page")]

    def test_setting_the_clock_restarts_mobile_caregiver_when_it_is_in_front(self, monkeypatch):
        from apt_log.ui import phonesettings

        stopped, launched = self._quiet(monkeypatch, front="com.tellus.evv.v2")
        set_to = []
        monkeypatch.setattr(phonesettings, "set_clock", set_to.append)
        monkeypatch.setattr(phonesettings, "forget_clock", lambda: None)
        steps = []
        macros.MACROS["clock_set"].run(MagicMock(), steps.append, "2026-09-02T15:30")
        assert set_to == ["2026-09-02T15:30"]
        assert launched and "com.tellus.evv.v2" in launched[0]
        assert "macro.step.clock_restart" in steps
        assert "com.tellus.evv.v2" not in macros._clock_dirty

    def test_every_care_app_is_closed_not_only_the_one_it_was_moved_for(
            self, monkeypatch):
        """A running app keeps the clock it started with. That was always
        true of Mobile Caregiver+ and just as true of the other three, which
        sat holding a stale hour until something else restarted them.

        Asked for in those words: close all the apps after a change so they
        can synchronise to the phone's time.
        """
        from apt_log import feed as feed_mod
        from apt_log.ui import phonesettings

        stopped, _ = self._quiet(monkeypatch, front="com.android.settings")
        monkeypatch.setattr(feed_mod, "last_care_app", lambda: "")
        monkeypatch.setattr(phonesettings, "set_clock", lambda _w: None)
        monkeypatch.setattr(phonesettings, "forget_clock", lambda: None)
        monkeypatch.setattr("apt_log.device.send_ui_action", lambda _a: None)
        macros.MACROS["clock_set"].run(MagicMock(), lambda _k: None,
                                       "2026-09-02T15:30")
        assert set(stopped) == set(feed_mod.CARE_APPS)

    def test_the_app_she_was_looking_at_is_the_one_brought_back(self, monkeypatch):
        """Whichever care app was in front, not Mobile Caregiver+ by name. A
        change made while looking at an app must not leave her on a
        launcher — and the other three stay closed and marked, so their next
        open is cold."""
        from apt_log.ui import phonesettings

        stopped, launched = self._quiet(monkeypatch, front="com.inmyteam.inmyteam")
        monkeypatch.setattr(phonesettings, "set_clock", lambda _w: None)
        monkeypatch.setattr(phonesettings, "forget_clock", lambda: None)
        macros.MACROS["clock_set"].run(MagicMock(), lambda _k: None, "2026-09-02T15:30")
        assert "com.tellus.evv.v2" in stopped and "com.inmyteam.inmyteam" in stopped
        assert launched and "com.inmyteam.inmyteam" in launched[-1]
        assert "com.inmyteam.inmyteam" not in macros._clock_dirty
        assert macros._clock_dirty.get("com.tellus.evv.v2") is True

    def test_a_change_made_on_the_settings_screen_leaves_it(self, monkeypatch):
        """The debug tab opens Date & time on the phone; a change made there
        must not leave the phone parked on it, or the next open lands on
        the screen the change just left."""
        from apt_log import feed as feed_mod
        from apt_log.ui import phonesettings

        _, launched = self._quiet(monkeypatch, front="com.android.settings")
        monkeypatch.setattr(feed_mod, "last_care_app", lambda: "com.inmyteam.inmyteam")
        monkeypatch.setattr(phonesettings, "reset_clock", lambda: None)
        monkeypatch.setattr(phonesettings, "forget_clock", lambda: None)
        steps = []
        macros.MACROS["clock_reset"].run(MagicMock(), steps.append)
        assert launched and "com.inmyteam.inmyteam" in launched[-1]
        assert "macro.step.clearing" in steps

    def test_a_time_that_will_not_parse_fails_the_macro_cleanly(self, monkeypatch):
        from apt_log.ui import phonesettings

        stopped, _ = self._quiet(monkeypatch)

        def refuse(_w):
            raise ValueError("no")

        monkeypatch.setattr(phonesettings, "set_clock", refuse)
        with pytest.raises(RuntimeError):
            macros.MACROS["clock_set"].run(MagicMock(), lambda _k: None, "half nine")
        assert stopped == [], "nothing restarted for a change that never happened"

    def test_the_clock_macros_are_registered_the_page_can_ask_for_them(self):
        assert macros.MACROS["clock_set"].takes_arg is True
        assert macros.MACROS["clock_reset"].takes_arg is False
        for name in ("clock_set", "clock_reset"):
            assert name not in macros.OPERATIONS, "they have their own control"


class TestAStopThatCanBeSeenAndOutgrown:
    """HHAeXchange+ stood down on Sep 1 under a walk bug fixed on Sep 2, and
    stayed down — invisibly — for three days. Two kinds of stop now, and a
    stand-down that announces itself."""

    def _runner(self, tmp_path):
        return macros.Runner(tmp_path / "req.json", tmp_path / "status.json")

    def test_a_refused_password_still_never_lapses(self, tmp_path, monkeypatch):
        runner = self._runner(tmp_path)
        runner.stop_auth("hhax_uma_login", "credentials_refused")
        # `macros.time` IS the `time` module: capture the real clock before
        # patching it, or the lambda calls itself.
        real = time.time
        monkeypatch.setattr(macros.time, "time",
                            lambda: real() + macros.AUTH_STOP_RETRY_AFTER * 50)
        assert runner.auth_stopped("hhax_uma_login")["why"] == "credentials_refused"

    def test_three_failures_lapse_after_the_cooldown_and_buy_three_more_tries(
            self, tmp_path, monkeypatch):
        runner = self._runner(tmp_path)
        for _ in range(macros.AUTH_MAX_TRIES):
            runner._auth_failed("hhax_uma_login")
        assert runner.auth_stopped("hhax_uma_login")["why"] == "too_many_failures"
        real = time.time
        # Not a second before.
        monkeypatch.setattr(macros.time, "time",
                            lambda: real() + macros.AUTH_STOP_RETRY_AFTER - 60)
        assert runner.auth_stopped("hhax_uma_login")
        monkeypatch.setattr(macros.time, "time",
                            lambda: real() + macros.AUTH_STOP_RETRY_AFTER + 60)
        assert runner.auth_stopped("hhax_uma_login") == {}
        # The count starts over: two more failures do not stop it again.
        for _ in range(macros.AUTH_MAX_TRIES - 1):
            runner._auth_failed("hhax_uma_login")
        assert runner.auth_stopped("hhax_uma_login") == {}
        runner._auth_failed("hhax_uma_login")
        assert runner.auth_stopped("hhax_uma_login")["why"] == "too_many_failures"

    def test_a_stand_down_is_pushed_to_a_phone(self, tmp_path, monkeypatch):
        from apt_log import push

        sent = []
        monkeypatch.setattr(push, "send",
                            lambda title, body, url="/app", tag="": sent.append((title, body, url, tag)))
        self._runner(tmp_path).stop_auth("hhax_uma_login", "too_many_failures", tries=3)
        assert len(sent) == 1
        title, body, url, tag = sent[0]
        assert "HHAeXchange+" in title and "HHAeXchange+" in body
        assert url == "/app" and tag == "auth-stop-hhax_uma_login"

    def test_the_same_stop_twice_is_announced_once(self, tmp_path, monkeypatch):
        from apt_log import push

        sent = []
        monkeypatch.setattr(push, "send", lambda *a, **k: sent.append(a))
        runner = self._runner(tmp_path)
        runner.stop_auth("inmyteam_login", "too_many_failures")
        runner.stop_auth("inmyteam_login", "too_many_failures")
        assert len(sent) == 1

    def test_a_push_that_fails_does_not_fail_the_stop(self, tmp_path, monkeypatch):
        from apt_log import push

        def boom(*_a, **_k):
            raise RuntimeError("no channel")

        monkeypatch.setattr(push, "send", boom)
        runner = self._runner(tmp_path)
        runner.stop_auth("inmyteam_login", "credentials_refused")
        assert runner.auth_stopped("inmyteam_login")["why"] == "credentials_refused"


class TestTheClockCannotBeMovedWhileTheSettingIsOff:
    """The gate is in the macro because the macro is where everything
    arrives.

    The launcher, the settings tab and anything written next all reach the
    clock the same way: they ask this process to run `clock_set`. Hiding the
    button is worth doing and is done, but a hidden button is a decoration
    on top of a capability that still exists.
    """

    def _phone(self, monkeypatch, unlocked):
        from apt_log import prefs
        from apt_log.ui import phonesettings

        set_to, reset = [], []
        monkeypatch.setattr(prefs, "clock_unlocked", lambda *a, **k: unlocked)
        monkeypatch.setattr(phonesettings, "set_clock", set_to.append)
        monkeypatch.setattr(phonesettings, "reset_clock",
                            lambda: reset.append(True))
        monkeypatch.setattr(phonesettings, "forget_clock", lambda: None)
        monkeypatch.setattr(macros, "_after_clock_change", lambda _r: None)
        return set_to, reset

    def test_a_locked_clock_refuses_the_set(self, monkeypatch):
        set_to, _ = self._phone(monkeypatch, unlocked=False)
        with pytest.raises(macros.ClockLocked):
            macros.MACROS["clock_set"].run(MagicMock(), lambda _k: None,
                                           "2026-09-02T15:30")
        assert set_to == [], "the phone was written to anyway"

    def test_and_nothing_is_reported_as_having_happened(self, monkeypatch):
        """A refusal that has already said "Setting the phone's clock…" is a
        refusal the page renders as a change."""
        self._phone(monkeypatch, unlocked=False)
        steps = []
        with pytest.raises(macros.ClockLocked):
            macros.MACROS["clock_set"].run(MagicMock(), steps.append,
                                           "2026-09-02T15:30")
        assert steps == []

    def test_an_unlocked_clock_is_set_as_before(self, monkeypatch):
        set_to, _ = self._phone(monkeypatch, unlocked=True)
        macros.MACROS["clock_set"].run(MagicMock(), lambda _k: None,
                                       "2026-09-02T15:30")
        assert set_to == ["2026-09-02T15:30"]

    @pytest.mark.parametrize("unlocked", [True, False])
    def test_the_reset_is_never_gated(self, monkeypatch, unlocked):
        """It moves the clock TOWARDS the network's time, which is the safe
        direction — and the lock itself needs it: turning the setting off
        puts the phone back on automatic."""
        _, reset = self._phone(monkeypatch, unlocked=unlocked)
        macros.MACROS["clock_reset"].run(MagicMock(), lambda _k: None)
        assert reset == [True]


class TestTheWalkStandsDownForADialog:
    """"I cannot finalize a visit."

    The log said it exactly:

        11:05:53  the confirm dialog opens      (9 tappable -> 2)
        11:05:54  walking the page for a whole-page document
        11:06:20  stitched 10 captures
        11:06:24  the dialog is gone, the visit not ended

    "¿Estás seguro de que quieres terminar la visita?" went up, the walker
    scrolled the screen out from under it, and it died before anybody could
    press Sí. Every press of Finalize did this.
    """

    def _doc(self, tmp_path, elements):
        doc = {"id": "f1", "app": "com.tellus.evv.v2",
               "activity": "dashboardactivity", "blocked": "", "full": False,
               "screen": "home", "canvas": False, "size": [1080, 2340],
               "elements": elements, "statics": []}
        target = tmp_path / "screen.json"
        target.write_text(json.dumps(doc), encoding="utf-8")
        return target

    def _runner(self, target, monkeypatch):
        """Past the gates that come BEFORE the one under test.

        `maybe_stitch` refuses with no viewer and refuses over a running
        macro, so a test that does not stub those proves nothing about the
        guard below them — it would pass with the guard deleted.
        """
        class Idle:
            state = "idle"

        monkeypatch.setattr(macros, "someone_is_watching", lambda _p: True)
        monkeypatch.setattr(macros, "read_status", lambda _p: Idle())
        runner = macros.Runner()
        runner._screen_path = target
        return runner

    DIALOG = [{"rid": "button2", "b": [0, 0, 10, 10]},
              {"rid": "button1", "b": [20, 0, 30, 10]}]
    PAGE = [{"rid": "main_back_button", "b": [0, 0, 10, 10]},
            {"rid": "", "b": [20, 2119, 1060, 2189]},
            {"rid": "action_tab_patient", "b": [0, 2210, 10, 2280]}]

    def test_a_dialog_is_never_walked(self, tmp_path, monkeypatch):
        from apt_log import sign as sign_mod

        monkeypatch.setattr(sign_mod, "in_flight", lambda: False)
        from apt_log import resident

        walked = []
        monkeypatch.setattr(resident, "run",
                            lambda fn: walked.append(True) or True)
        runner = self._runner(self._doc(tmp_path, self.DIALOG), monkeypatch)
        assert runner.maybe_stitch() is False
        assert walked == [], "the walk scrolled a dialog off the screen"

    def test_the_same_page_without_one_is_walked_as_before(self, tmp_path,
                                                           monkeypatch):
        """The guard has to be the dialog, not the page: this is the very
        screen Finalize sits on, and it is stitched normally."""
        from apt_log import resident, sign as sign_mod

        monkeypatch.setattr(sign_mod, "in_flight", lambda: False)
        monkeypatch.setattr(resident, "run", lambda fn: True)
        runner = self._runner(self._doc(tmp_path, self.PAGE), monkeypatch)
        assert runner.maybe_stitch() is True

    @pytest.mark.parametrize("rid", ["button1", "button2", "button3"])
    def test_any_of_androids_own_alert_buttons_counts(self, rid):
        """Framework ids, not this app's — which is what makes the guard
        cover the dialogs nobody has met yet."""
        assert macros._a_dialog_is_up({"elements": [{"rid": rid}]})

    def test_and_an_ordinary_control_does_not(self):
        assert not macros._a_dialog_is_up({"elements": [{"rid": "button_ok"}]})
        assert not macros._a_dialog_is_up({"elements": [{"rid": ""}]})
        assert not macros._a_dialog_is_up({})

    def test_a_tap_of_ours_was_never_the_thing_that_saved_it(self):
        """STITCH_TAP_QUIET watches the poke the WEB process writes. She was
        at the phone pressing it with her thumb — no tap of ours, no quiet
        window. The dialog has to be its own evidence."""
        assert macros.STITCH_TAP_QUIET > 0
        assert macros._a_dialog_is_up({"elements": [{"rid": "button1"}]})


class TestHomeMeansTheDaysVisits:
    """"The little home icon should return the user back to where all of the
    patients are for the day ... after exiting it kinda gets stuck on the
    completion."

    It was stuck because the button did nothing at all. `feed.screen_for`
    keys on the ACTIVITY, and Mobile Caregiver+ has exactly one:
    DashboardActivity is the day's visit list, the visit detail and the
    sign-off page alike. So the atlas answered "home" wherever it stood,
    `_app_home` broke out of its loop having pressed nothing, and App Home
    returned you to the page you were already on.

    Watched live on the phone: run from a visit detail, it left the phone on
    the visit detail. A plain Back from that same page DOES reach the list —
    the navigation was never the problem, the question was.
    """

    FOCUS = "com.tellus.evv.v2/com.tellus.evv.activities.DashboardActivity"
    LIST = '<node resource-id="com.tellus.evv.v2:id/compose_view_visit_calendar"/>'
    DETAIL = '<node resource-id="com.tellus.evv.v2:id/compose_view_visit_details"/>'
    SIGN_OFF = '<node resource-id="com.tellus.evv.v2:id/compose_view_visit_sign_off"/>'

    def test_the_days_visits_are_home(self):
        assert macros._at_app_home("com.tellus.evv.v2", self.FOCUS, self.LIST)

    @pytest.mark.parametrize("page", ["DETAIL", "SIGN_OFF"])
    def test_and_the_pages_she_gets_stuck_on_are_not(self, page):
        """The two she reported: the visit detail after a check-in, and the
        sign-off after a check-out. Both used to answer "home"."""
        tree = getattr(self, page)
        assert not macros._at_app_home("com.tellus.evv.v2", self.FOCUS, tree)

    def test_an_unreadable_tree_falls_back_to_the_atlas(self):
        """Never a blind Back. With nothing to read, this answers exactly
        what it answered before the page ids existed — which on this app is
        "home", so the walk stops rather than pressing into the dark."""
        assert macros._at_app_home("com.tellus.evv.v2", self.FOCUS, "")

    def test_an_app_with_no_page_ids_is_untouched(self):
        """inMyTeam has its own answer to this question (`_the_drawer`) and
        HHAeXchange+ has a real atlas. Neither changes."""
        assert macros._at_app_home("com.inmyteam.inmyteam",
                                   "com.inmyteam.inmyteam/.MainActivity",
                                   self.DETAIL)

    def test_the_ids_are_the_apps_own_and_the_three_pages_are_distinct(self):
        """If the app ever renames them this falls back to the atlas, which
        is where it was before — but the names are worth pinning, because a
        typo here is a button that silently does nothing again."""
        assert macros.HOME_PAGE_IDS["com.tellus.evv.v2"] == \
            "compose_view_visit_calendar"
        assert macros.HOME_PAGE_IDS["com.tellus.evv.v2"] not in self.DETAIL
        assert macros.HOME_PAGE_IDS["com.tellus.evv.v2"] not in self.SIGN_OFF

    def test_the_walk_presses_back_until_the_visits_list_appears(self):
        """The end-to-end shape, and the coverage the atlas tests can no
        longer give: from a visit detail, one Back reaches the list and the
        walk stops there. Timed on the phone, that is exactly what happens —
        the navigation was never broken, only the question."""
        from unittest.mock import MagicMock, patch as patch_mod

        pkg = "com.tellus.evv.v2"
        pages = [self.DETAIL, self.DETAIL, self.LIST, self.LIST]
        backs = []
        driver = MagicMock()

        with patch_mod.object(macros, "_front_package", return_value=pkg), \
                patch_mod("apt_log.feed.current_focus",
                          return_value=self.FOCUS), \
                patch_mod.object(macros, "_live_tree",
                                 side_effect=lambda _d:
                                     pages.pop(0) if pages else self.LIST), \
                patch_mod("apt_log.device.send_ui_action",
                          lambda *a, **k: backs.append(1)), \
                patch_mod.object(macros, "_forget_stitched", lambda _a: None), \
                patch_mod("apt_log.macros.time.sleep"):
            macros._app_home(driver, lambda _s: None)

        assert backs == [1], "one Back from a visit detail, then stop"
        driver.activate_app.assert_not_called()

    def test_it_does_not_press_when_it_is_already_on_the_list(self):
        """The commonest case: she presses Home from the list to refresh her
        eyes on the statuses. Pressing Back from there would leave the app."""
        from unittest.mock import MagicMock, patch as patch_mod

        pkg = "com.tellus.evv.v2"
        backs = []
        driver = MagicMock()

        with patch_mod.object(macros, "_front_package", return_value=pkg), \
                patch_mod("apt_log.feed.current_focus",
                          return_value=self.FOCUS), \
                patch_mod.object(macros, "_live_tree",
                                 side_effect=lambda _d: self.LIST), \
                patch_mod("apt_log.device.send_ui_action",
                          lambda *a, **k: backs.append(1)), \
                patch_mod.object(macros, "_forget_stitched", lambda _a: None), \
                patch_mod("apt_log.macros.time.sleep"):
            macros._app_home(driver, lambda _s: None)

        assert backs == []

    def test_a_back_is_given_time_to_land_on_these_pages(self):
        """BACK_SETTLE was measured for "a keyevent and a redraw". These
        pages are Compose and took over three seconds on the phone; pressing
        again at 0.9s would spend the whole budget while the first press was
        still travelling and walk out of the app."""
        assert macros.BACK_LANDED > macros.BACK_SETTLE * 3
        assert macros.BACK_LANDED * 2 > macros.BACKS_TO_HOME * macros.BACK_SETTLE


class TestTheCloseIsWhatSeparatesANoticeFromAWall:
    """HHAeXchange+'s update dialog is dismissible until its deadline, and
    not after. The same dialog means two different things either side of that
    line, and the Close is the only thing that tells them apart:

        Close present ..  a notice. `feed._watch_update_nag` takes it, the
                          sign-in underneath is reachable, nobody is woken.
        Close absent ...  a wall. This function's business — a card on the
                          app page and the button that installs the update,
                          behind a person's confirmation.
    """

    def _doc(self, *rids, app="com.hhaexchange.uma"):
        return {"app": app,
                "elements": [{"rid": r, "txt": ""} for r in rids],
                "statics": []}

    def test_a_dismissible_notice_is_not_a_wall(self):
        doc = self._doc("app_update_dialog",
                        "app_update_do_not_show_checkbox",
                        "app_update_dialog_update_button",
                        "app_update_dialog_close_button")
        assert macros.update_wall_on_screen(doc) is False

    def test_the_same_dialog_without_a_close_is(self):
        doc = self._doc("app_update_dialog",
                        "app_update_dialog_update_button")
        assert macros.update_wall_on_screen(doc) is True

    def test_an_ordinary_hhax_screen_is_neither(self):
        assert macros.update_wall_on_screen(
            self._doc("schedule_screen_visit_search")) is False

    def test_mobile_caregivers_own_wall_still_reads(self):
        """It has no Close and no ids worth keying on — one button and a
        sentence — so it keeps the word markers it was found with."""
        doc = {"app": "com.tellus.evv.v2",
               "statics": [{"txt": "Existe una nueva versión disponible "
                                   "en la Play Store"}],
               "elements": [{"txt": "Actualizar ahora", "rid": ""}]}
        assert macros.update_wall_on_screen(doc) is True

    def test_and_an_app_nobody_has_mapped_is_never_walled(self):
        assert macros.update_wall_on_screen(
            {"app": "com.inmyteam.inmyteam",
             "elements": [{"rid": "app_update_dialog", "txt": ""}],
             "statics": []}) is False


class TestUmaMenuIsFoundFromAnyPage:
    """"could not find the menu", 30 November, on the Nieves row.

    HHAeXchange+ was brought forward from another app and resumed on a page
    without the bottom bar. The walk looked once, at once, and gave up. It
    now waits for the menu, and steps back one page at a time to the
    schedule that carries it — never out of the app.
    """

    def _run(self, menu_after_backs: int, focus="com.hhaexchange.uma/x",
             appears_after: float = 0.0):
        from apt_log import device as device_mod
        from apt_log import feed as feed_mod

        backs = []
        menu = MagicMock(name="Menú")
        start = {"t": None}

        def words(_driver, *_w):
            now = time.monotonic()
            if start["t"] is None:
                start["t"] = now
            if len(backs) >= menu_after_backs and \
                    now - start["t"] >= appears_after:
                return menu
            return None

        driver = MagicMock()
        with patch("apt_log.macros._words", side_effect=words), \
             patch("apt_log.macros._front_package",
                   return_value="com.hhaexchange.uma"), \
             patch.object(feed_mod, "current_focus", return_value=focus), \
             patch.object(device_mod, "send_ui_action",
                          side_effect=lambda a: backs.append(a)), \
             patch("apt_log.macros.time.sleep"), fast_clock():
            found = macros._find_uma_menu(driver)
        return found, backs, driver, menu

    def test_already_on_the_schedule_presses_nothing(self):
        found, backs, _d, menu = self._run(0)
        assert found is menu and backs == []

    def test_a_page_still_drawing_is_waited_for_not_backed_out_of(self):
        """The live failure was five seconds from press to error: the app
        had only just been activated."""
        found, backs, _d, menu = self._run(0, appears_after=3.0)
        assert found is menu and backs == []

    def test_from_a_visit_page_it_steps_back_to_the_schedule(self):
        found, backs, _d, menu = self._run(1)
        assert found is menu and backs == ["back"]

    def test_from_the_clock_in_map_it_takes_two(self):
        found, backs, _d, menu = self._run(2)
        assert found is menu and backs == ["back", "back"]

    def test_the_number_of_backs_is_bounded(self):
        found, backs, _d, _m = self._run(99)
        assert found is None
        assert backs == ["back"] * macros.UMA_MENU_BACKS

    def test_it_never_presses_back_outside_the_app(self):
        found, backs, driver, _m = self._run(
            99, focus="com.sec.android.app.launcher/.Launcher")
        assert found is None and backs == []
        driver.activate_app.assert_called_once_with("com.hhaexchange.uma")

    def test_the_walk_uses_it(self):
        src = Path("src/apt_log/macros.py").read_text(encoding="utf-8")
        body = src[src.index("def _walk_to_agency_picker"):]
        body = body[:body.index("def _find_uma_menu")]
        assert "_find_uma_menu(driver)" in body


class TestUmaOfflineModeIsRecovered:
    """24 December: HHAeXchange's sign-in service was down for three hours
    and HHAeXchange+ switched itself to its offline PIN screen. When the
    service came back the app stayed offline until restarted, and every
    sign-in in between pressed the empty PIN form and timed out."""

    def _run(self, offline_after_restart: bool, reason=None):
        import itertools

        from apt_log.secrets import (APP_PASSWORD, APP_USERNAME,
                                     MemorySecretProvider)

        driver = MagicMock()
        driver.current_activity = "com.hhaexchange.uma.AuthenticationActivity"
        driver.current_package = "com.hhaexchange.uma"
        state = {"restarted": False}
        adb_calls = []
        clicks = []

        def adb(cmd, **_kw):
            adb_calls.append(cmd)
            if cmd[2:4] == ["am", "force-stop"]:
                state["restarted"] = True
            return MagicMock(returncode=0)

        def offline():
            return not state["restarted"] or offline_after_restart

        def find_elements(_by, selector):
            if "offline_login_login_button" in selector:
                return [MagicMock()] if offline() else []
            if "Iniciar sesi" in selector:
                btn = MagicMock()
                btn.click.side_effect = lambda: clicks.append(selector)
                return [btn]
            if 'resource-id="email"' in selector:
                # The online form appears once the app is back online and
                # its sign-in has been pressed.
                return [MagicMock()] if (not offline() and clicks) else []
            return []
        driver.find_elements.side_effect = find_elements

        provider = MemorySecretProvider(**{APP_USERNAME: "u",
                                           APP_PASSWORD: "p"})
        with patch("apt_log.macros.wake_display"), \
             patch("apt_log.secrets.FileSecretProvider",
                   return_value=provider), \
             patch("apt_log.macros.subprocess.run", side_effect=adb), \
             patch("apt_log.macros._uma_offline_reason",
                   return_value=reason or "down"), \
             patch("apt_log.macros.time.sleep"), \
             patch("apt_log.macros.time.monotonic",
                   side_effect=itertools.count(step=0.5)):
            try:
                macros.MACROS["hhax_uma_login"].run(driver, lambda _k: None)
                error = None
            except RuntimeError as exc:
                error = str(exc)
        return adb_calls, clicks, error

    def test_the_offline_form_is_restarted_not_pressed(self):
        adb_calls, clicks, _error = self._run(offline_after_restart=False)
        assert sum(c[2:4] == ["am", "force-stop"] for c in adb_calls) == 1
        assert any(c[2] == "monkey" for c in adb_calls)
        # The press that happened was on the ONLINE screen, after the
        # restart: never on the offline form's own "Iniciar sesión".
        assert len(clicks) == 1

    def test_still_offline_says_why_instead_of_waiting_out_the_minute(self):
        adb_calls, clicks, error = self._run(
            offline_after_restart=True,
            reason="HHAeXchange's sign-in service is down (HTTP 503)")
        assert sum(c[2:4] == ["am", "force-stop"] for c in adb_calls) == 1
        assert clicks == []
        assert error and "HTTP 503" in error


class TestUmaOfflineReason:
    def test_a_server_error_is_named(self):
        assert "down (HTTP 503)" in macros._uma_offline_reason(
            fetch=lambda url: 503)

    def test_an_http_error_is_read_too(self):
        from urllib.error import HTTPError

        def fetch(url):
            raise HTTPError(url, 503, "Service Unavailable", {}, None)

        assert "HTTP 503" in macros._uma_offline_reason(fetch=fetch)

    def test_no_network_points_at_the_phone(self):
        def fetch(url):
            raise OSError("unreachable")

        assert "internet" in macros._uma_offline_reason(fetch=fetch)

    def test_a_service_that_answers_is_not_blamed(self):
        assert "although" in macros._uma_offline_reason(fetch=lambda u: 200)

    def test_it_asks_the_service_the_app_asks(self):
        seen = []
        macros._uma_offline_reason(fetch=lambda u: seen.append(u) or 200)
        assert seen == ["https://secure.hhaexchange.com/"
                        ".well-known/openid-configuration"]
