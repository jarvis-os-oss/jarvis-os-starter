"""Tests for the cron-policy-pin plugin (stdlib unittest, runs without Hermes installed).

Run: python3 -m unittest tests.test_cron_policy_pin -v
"""
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_DIR = os.path.join(ROOT, "plugins", "cron-policy-pin")
SHIPPED_POLICY = os.path.join(PLUGIN_DIR, "policy.json")


def _load():
    spec = importlib.util.spec_from_file_location(
        "cron_policy_pin_under_test", os.path.join(PLUGIN_DIR, "__init__.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _shipped():
    with open(SHIPPED_POLICY, encoding="utf-8") as fh:
        return json.load(fh)


def _configured(**extra):
    """The shipped policy with its placeholders replaced, as an operator would do."""
    cfg = _shipped()
    cfg["provider"] = "test-provider"
    for key, model in (("A", "small-1"), ("B", "medium-1"), ("C", "large-1")):
        cfg["classes"][key]["model"] = model
    cfg.update(extra)
    return cfg


class Base(unittest.TestCase):
    policy = staticmethod(_configured)

    def setUp(self):
        self.m = _load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.logp = os.path.join(self.tmp, "pin.log")
        env = mock.patch.dict(os.environ, {"CRON_POLICY_PIN_LOG": self.logp})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CRON_POLICY_PIN_DISABLE", None)
        self.use(self.policy())
        self.store = {}
        self.updates = []
        self.m._get_job = self.store.get
        self.m._update_job = self._save

    def _save(self, job_id, updates):
        self.updates.append((job_id, dict(updates)))
        self.store[job_id].update(updates)

    def use(self, cfg):
        path = os.path.join(self.tmp, "policy.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(cfg if isinstance(cfg, str) else json.dumps(cfg))
        os.environ["CRON_POLICY_PIN_CONFIG"] = path

    def create(self, **job):
        self.store["j1"] = {"id": "j1", "prompt": "x", **job}
        self.m._on_post_tool_call(tool_name="cronjob_manage", args={"action": "create"},
                                  result=json.dumps({"success": True, "job_id": "j1"}))
        return self.store["j1"]

    def pre(self, **args):
        return self.m._on_pre_tool_call(tool_name="cronjob_manage", args=args)

    def events(self):
        if not os.path.exists(self.logp):
            return []
        with open(self.logp, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]


class TestShippedPolicyIsInert(Base):
    """With placeholders in the policy the plugin must neither pin nor block."""
    policy = staticmethod(_shipped)

    def test_no_pin_only_a_hint(self):
        with self.assertLogs(self.m.logger, level="WARNING") as logs:
            job = self.create(name="Birthday reminder")
        self.assertNotIn("model", job)
        self.assertEqual(self.updates, [])
        self.assertIn("placeholder", logs.output[0])
        self.assertEqual(self.events()[-1]["event"], "not_configured")

    def test_no_block_even_with_patterns(self):
        self.use({**_shipped(), "denied_model_patterns": ["."], "allowed_model_patterns": ["^x$"]})
        self.assertIsNone(self.pre(action="create", model="any-model"))

    def test_one_remaining_placeholder_keeps_it_inert(self):
        for path in (("provider",), ("classes", "A", "model"), ("classes", "C", "model")):
            cfg = _configured()
            node = cfg
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = "REPLACE_WITH_SOMETHING"
            self.use(cfg)
            with self.assertLogs(self.m.logger, level="WARNING"):
                self.create(name="Digest")
            self.assertEqual(self.updates, [], path)

    def test_ships_placeholders_and_no_model_rules(self):
        cfg = _shipped()
        values = [cfg["provider"]] + [c["model"] for c in cfg["classes"].values()]
        for value in values:
            self.assertTrue(value.startswith("REPLACE_WITH_"), value)
        self.assertEqual(cfg["allowed_model_patterns"], [])
        self.assertEqual(cfg["denied_model_patterns"], [])


class TestClassify(Base):
    def cls(self, name, prompt="short", **job):
        return self.m.classify(_configured(), {"name": name, "prompt": prompt, **job})[0]

    def test_routine_is_a(self):
        for name in ("Birthday reminder", "Water nudge"):
            self.assertEqual(self.cls(name), "A", name)

    def test_text_work_and_unknown_are_b(self):
        for name in ("Morning briefing", "Newsletter digest", "Something", "Status", "Check"):
            self.assertEqual(self.cls(name), "B", name)

    def test_heavy_is_c_from_name_or_prompt(self):
        self.assertEqual(self.cls("Nightly code review"), "C")
        self.assertEqual(self.cls("Daily", "look at the portfolio"), "C")

    def test_monitor_gate_is_b(self):
        self.assertEqual(self.cls("Feed reminder", monitor_script="gate.sh"), "B")
        self.assertEqual(self.cls("Feed reminder", monitor_url="https://example.com"), "B")

    def test_risk_or_b_word_lifts_a(self):
        self.assertEqual(self.cls("Reminder", "also read the inbox"), "B")
        self.assertEqual(self.cls("Reminder", "write a digest"), "B")

    def test_every_risk_word_lifts_a(self):
        for word in _shipped()["risk"]:
            self.assertIn(self.cls("Reminder " + word), ("B", "C"), word)
            self.assertIn(self.cls("Reminder", "please " + word), ("B", "C"), word)

    def test_long_prompt_is_not_a(self):
        self.assertEqual(self.cls("Reminder", "a" * 2000), "B")

    def test_monitor_name_ignores_c_word_in_prompt_only(self):
        self.assertEqual(self.cls("Mail monitor", "never deploy anything"), "B")
        self.assertEqual(self.cls("Backup monitor"), "C")

    def test_match_only_at_word_start_and_unicode_safe(self):
        self.assertEqual(self.cls("Reminder", "nothing hardcoded"), "A")
        cfg = _configured(keywords={"A": ["erinnerung"], "B": [], "C": ["k\u00fcndig"]})
        self.assertEqual(self.m.classify(cfg, {"name": "K\u00dcNDIGUNG Erinnerung"})[0], "C")
        self.assertEqual(self.m.classify(cfg, {"name": "\u00fcerinnerung"})[1], "default")


class TestPin(Base):
    def test_fills_all_missing_fields(self):
        job = self.create(name="Birthday reminder")
        self.assertEqual((job["model"], job["provider"], job["reasoning_effort"]),
                         ("small-1", "test-provider", "low"))
        job = self.create(name="Security audit")
        self.assertEqual((job["model"], job["reasoning_effort"]), ("large-1", "medium"))

    def test_explicit_values_stay(self):
        job = self.create(name="Reminder", model="own", provider="own-p", reasoning_effort="high")
        self.assertEqual((job["model"], job["provider"], job["reasoning_effort"]),
                         ("own", "own-p", "high"))
        self.assertEqual(self.updates, [])
        self.assertEqual(self.events()[-1]["event"], "noop")

    def test_model_and_provider_are_never_mixed(self):
        self.create(name="Reminder", model="own")
        self.assertEqual(self.updates[-1][1], {"reasoning_effort": "low"})
        self.create(name="Reminder", provider="own-p")
        self.assertEqual(self.updates[-1][1], {"reasoning_effort": "low"})

    def test_own_endpoint_never_gets_the_policy_provider(self):
        job = self.create(name="Reminder", base_url="https://llm.example.com/v1")
        self.assertEqual(self.updates[-1][1], {"reasoning_effort": "low"})
        self.assertNotIn("provider", job)

    def test_no_agent_job_untouched(self):
        self.create(name="Poller", no_agent=True)
        self.assertEqual(self.updates, [])
        self.assertEqual(self.events()[-1]["event"], "skip")

    def test_only_successful_create_of_the_cron_tool(self):
        self.store["j1"] = {"id": "j1", "name": "x", "prompt": "x"}
        ok = json.dumps({"success": True, "job_id": "j1"})
        for tool, args, result in (
                ("cronjob_manage", {"action": "list"}, ok),
                ("terminal", {"action": "create"}, ok),
                ("cronjob_manage", {"action": "create"}, json.dumps({"success": False, "job_id": "j1"})),
                ("cronjob_manage", {"action": "create"}, "not json"),
                ("cronjob_manage", None, None)):
            self.m._on_post_tool_call(tool_name=tool, args=args, result=result)
        self.assertEqual(self.updates, [])

    def test_kill_switch(self):
        self.use(_configured(denied_model_patterns=["."]))
        os.environ["CRON_POLICY_PIN_DISABLE"] = "1"
        self.assertNotIn("model", self.create(name="Digest"))
        self.assertIsNone(self.pre(action="create", model="x"))

    def test_log_never_contains_the_prompt(self):
        self.create(name="Digest", prompt="CONFIDENTIAL-PROMPT")
        with open(self.logp, encoding="utf-8") as fh:
            self.assertNotIn("CONFIDENTIAL-PROMPT", fh.read())
        self.assertEqual((self.events()[-1]["event"], self.events()[-1]["class"]), ("pinned", "B"))

    def test_default_log_lives_in_hermes_home(self):
        del os.environ["CRON_POLICY_PIN_LOG"]
        os.environ["HERMES_HOME"] = self.tmp
        self.create(name="Digest")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "logs", "cron_policy_pin.log")))


class TestModelRules(Base):
    def test_no_rules_block_nothing(self):
        self.assertIsNone(self.pre(action="create", model="any-model"))

    def test_denied_pattern_blocks_create_and_update(self):
        self.use(_configured(denied_model_patterns=["^premium-"]))
        for action in ("create", "update"):
            out = self.pre(action=action, model="Premium-9")
            self.assertEqual(out["action"], "block")
            self.assertIn("medium-1", out["message"])
        self.assertIsNone(self.pre(action="create", model="medium-1"))
        self.assertIsNone(self.pre(action="list", model="premium-9"))
        self.assertIsNone(self.pre(action="create"))

    def test_patterns_ignore_case_on_both_sides(self):
        for pattern in ("^Premium-", "^premium-", r"^\D+-9$"):
            for model in ("Premium-9", "premium-9"):
                self.use(_configured(denied_model_patterns=[pattern]))
                self.assertEqual(self.pre(action="create", model=model)["action"], "block", (pattern, model))
                self.use(_configured(allowed_model_patterns=[pattern]))
                self.assertIsNone(self.pre(action="create", model=model), (pattern, model))

    def test_allowed_patterns_are_exclusive(self):
        self.use(_configured(allowed_model_patterns=["^(small|medium|large)-"]))
        self.assertIsNone(self.pre(action="create", model="small-2"))
        self.assertEqual(self.pre(action="create", model="other")["action"], "block")

    def test_stored_violation_is_reported_not_changed(self):
        self.use(_configured(denied_model_patterns=["^premium-"]))
        with self.assertLogs(self.m.logger, level="WARNING"):
            job = self.create(name="Digest", model="premium-9")
        self.assertEqual(job["model"], "premium-9")
        self.assertEqual(self.updates, [])
        self.assertEqual(self.events()[-1]["event"], "violation")


class TestFailOpen(Base):
    def test_broken_policies(self):
        no_class = _configured()
        del no_class["classes"]["B"]
        for bad in ("{oops", "[]", no_class, _configured(provider=""),
                    _configured(default_class="Z"), _configured(keywords=[]),
                    _configured(risk="mail"), _configured(a_max_prompt_chars="many"),
                    _configured(denied_model_patterns=["("])):
            self.use(bad)
            with self.assertLogs(self.m.logger, level="WARNING"):
                self.create(name="Digest")
            self.assertEqual(self.updates, [], bad)
            self.assertEqual(self.events()[-1]["event"], "config_error", bad)
            with self.assertLogs(self.m.logger, level="WARNING"):
                self.assertIsNone(self.pre(action="create", model="x"))

    def test_missing_policy_file(self):
        os.environ["CRON_POLICY_PIN_CONFIG"] = os.path.join(self.tmp, "missing.json")
        with self.assertLogs(self.m.logger, level="WARNING"):
            self.create(name="Digest")
        self.assertEqual(self.updates, [])

    def test_store_error_is_swallowed(self):
        self.m._update_job = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertLogs(self.m.logger, level="WARNING"):
            self.create(name="Digest")
        self.assertEqual(self.events()[-1]["event"], "error")

    def test_unwritable_log_does_not_stop_the_pin(self):
        os.environ["CRON_POLICY_PIN_LOG"] = os.path.join(self.logp, "sub", "x.log")
        open(self.logp, "w").close()
        with self.assertLogs(self.m.logger, level="WARNING"):
            self.assertEqual(self.create(name="Digest")["model"], "medium-1")


class TestProposedJobs(Base):
    """A proposed job is stored after the confirmation, without a post_tool_call. Runs against a
    stand-in for tools.cronjob_turn_proposals, the real one is covered below."""

    PROPOSED = json.dumps({"success": True, "proposed": True, "name": "Birthday reminder"})

    def setUp(self):
        super().setUp()
        os.environ["HERMES_HOME"] = self.home = os.path.join(self.tmp, "home-a")
        self.saved_id = "j1"
        self.proposals = types.ModuleType("tools.cronjob_turn_proposals")
        self.proposals._save = lambda proposal: self.saved_id
        tools = types.ModuleType("tools")
        tools.cronjob_turn_proposals = self.proposals
        constants = types.ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: os.environ["HERMES_HOME"]
        fakes = mock.patch.dict(sys.modules, {
            "tools": tools, "tools.cronjob_turn_proposals": self.proposals, "hermes_constants": constants})
        fakes.start()
        self.addCleanup(fakes.stop)
        self.unload = []
        self.store["j1"] = {"id": "j1", "name": "Birthday reminder", "prompt": "x"}

    def register(self, module=None):
        (module or self.m).register(types.SimpleNamespace(
            register_hook=lambda name, fn: None, on_unload=self.unload.append))

    def propose(self):
        self.m._on_post_tool_call(tool_name="cronjob_manage", args={"action": "create"}, result=self.PROPOSED)

    def test_pinned_when_the_confirmed_job_is_saved(self):
        self.register()
        self.propose()
        self.assertEqual(self.updates, [])
        self.assertEqual(self.proposals._save(object()), "j1")
        self.assertEqual(self.store["j1"]["model"], "small-1")
        self.assertEqual([e["event"] for e in self.events()], ["proposed", "pinned"])

    def test_refused_save_pins_nothing(self):
        self.register()
        self.saved_id = None
        self.assertIsNone(self.proposals._save(object()))
        self.assertEqual((self.updates, self.events()), ([], []))

    def test_pin_error_never_breaks_the_save(self):
        self.register()
        self.m._update_job = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertLogs(self.m.logger, level="WARNING"):
            self.assertEqual(self.proposals._save(object()), "j1")

    def test_placeholders_and_kill_switch_apply(self):
        self.register()
        self.use(_shipped())
        with self.assertLogs(self.m.logger, level="WARNING"):
            self.proposals._save(object())
        self.use(_configured())
        os.environ["CRON_POLICY_PIN_DISABLE"] = "1"
        self.proposals._save(object())
        self.assertEqual(self.updates, [])

    def test_other_profile_in_the_same_process_is_left_alone(self):
        self.register()
        os.environ["HERMES_HOME"] = os.path.join(self.tmp, "home-b")
        self.assertEqual(self.proposals._save(object()), "j1")
        self.assertEqual((self.updates, self.events()), ([], []))

    def test_two_profiles_each_use_their_own_plugin(self):
        self.register()
        other = _load()
        other._pin_job = mock.Mock()
        os.environ["HERMES_HOME"] = os.path.join(self.tmp, "home-b")
        self.register(other)
        self.proposals._save(object())
        other._pin_job.assert_called_once_with("j1")
        self.assertEqual(self.updates, [])

    def test_reload_pins_once_and_unload_stops(self):
        self.register()
        self.register()
        self.proposals._save(object())
        self.assertEqual([e["event"] for e in self.events()], ["pinned"])
        for undo in self.unload:
            undo()
        self.store["j1"] = {"id": "j1", "name": "Digest", "prompt": "x"}
        self.assertEqual(self.proposals._save(object()), "j1")
        self.assertNotIn("model", self.store["j1"])

    def test_changed_hermes_internals_are_reported(self):
        del self.proposals._save
        with self.assertLogs(self.m.logger, level="WARNING"):
            self.register()
        with self.assertLogs(self.m.logger, level="WARNING") as logs:
            self.propose()
        self.assertIn("not be pinned", logs.output[0])
        self.assertEqual((self.events()[-1]["event"], self.events()[-1]["name"]),
                         ("proposal_not_covered", "Birthday reminder"))


class TestRegister(Base):
    def test_hooks_also_without_hermes(self):
        seen = []
        with mock.patch.dict(sys.modules, {"tools": None, "tools.cronjob_turn_proposals": None}):
            self.m.register(types.SimpleNamespace(register_hook=lambda name, fn: seen.append(name)))
        self.assertEqual(seen, ["pre_tool_call", "post_tool_call"])


class TestRealCronStore(Base):
    """Real cron.jobs store in a temp dir. Skipped when the Hermes package is not importable."""

    def test_pin_is_stored(self):
        try:
            from cron import jobs
        except Exception:
            self.skipTest("hermes cron package not importable in this interpreter")
        fresh = _load()
        with jobs.use_cron_store(self.tmp):
            job = jobs.create_job(prompt="drink water", schedule="0 11 * * 1-5", name="Water nudge")
            fresh._on_post_tool_call(tool_name="cronjob_manage", args={"action": "create"},
                                     result=json.dumps({"success": True, "job_id": job["id"]}))
            stored = jobs.get_job(job["id"])
        self.assertEqual((stored["model"], stored["provider"], stored["reasoning_effort"]),
                         ("small-1", "test-provider", "low"))

    def test_proposed_job_is_pinned_after_the_real_save(self):
        """The way of a proposal: real create handler, proposed_result, hook, confirmation, _save."""
        try:
            from cron import jobs
            from tools import cronjob_consent, cronjob_tools, cronjob_turn_proposals as proposals
        except Exception:
            self.skipTest("hermes tools package not importable in this interpreter")
        os.environ["HERMES_HOME"] = self.tmp
        fresh, undo = _load(), []
        args = {"action": "create", "name": "Water nudge", "prompt": "drink water", "schedule": "0 11 * * 1-5"}
        turn = proposals.TurnProposals()
        original = proposals._save
        self.addCleanup(setattr, proposals, "_save", original)
        with jobs.use_cron_store(self.tmp), \
                mock.patch.object(cronjob_consent, "_skip_reason", return_value=None), \
                mock.patch.object(cronjob_consent, "_refuse_unwatched"):
            fresh.register(types.SimpleNamespace(register_hook=lambda *a: None, on_unload=undo.append))
            token = proposals._turn.set(turn)
            try:
                result = cronjob_tools._cronjob_handler(args)
            finally:
                proposals._turn.reset(token)
            self.assertTrue(json.loads(result).get("proposed"), result)
            self.assertNotIn("job_id", json.loads(result))
            fresh._on_post_tool_call(tool_name="cronjob_manage", args=args, result=result)
            self.assertEqual(jobs.load_jobs(), [])
            job_id = proposals._save(turn.proposals[0])
            stored = jobs.get_job(job_id)
        self.assertEqual((stored["model"], stored["provider"], stored["reasoning_effort"]),
                         ("small-1", "test-provider", "low"))
        self.assertEqual([e["event"] for e in self.events()], ["proposed", "pinned"])


if __name__ == "__main__":
    unittest.main()
