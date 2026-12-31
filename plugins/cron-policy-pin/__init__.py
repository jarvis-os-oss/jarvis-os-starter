"""cron-policy-pin: pins new cron jobs to the model your policy assigns to them.

HOW IT WORKS (no upstream file is changed, stdlib only)
The cronjob_manage tool does not pass model, provider or reasoning_effort on to the
cron store, so changing the tool arguments would have no effect. Instead:
* post_tool_call: after a successful create, read the job_id from the result and fill
  the MISSING fields of the stored job through cron.jobs.update_job.
* Proposed jobs: a job the agent only suggests is stored later, once the user confirms it,
  and Hermes fires no hook for that. register() therefore wraps the function that stores it
  (tools.cronjob_turn_proposals._save) in memory and pins right after it. That function is
  internal to Hermes: if a release renames it, proposals are logged as proposal_not_covered.
* pre_tool_call: block create/update when the caller names a model that
  allowed_model_patterns / denied_model_patterns in policy.json rule out.

RULES
* Values that are already set stay. Model and provider are only filled as a pair, and never
  for a job with its own base_url.
* Script jobs (no_agent) are never touched.
* A placeholder left in policy.json: no pin, no block, only a hint in the log.
* Fail-open: a broken policy or an error in a hook never makes job creation fail.
* The JSONL log never contains prompts.
* Kill switch: CRON_POLICY_PIN_DISABLE=1.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_TOOL = "cronjob_manage"
_DEFAULT_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "policy.json")
_PLACEHOLDER = "REPLACE_WITH_"
_WRAPPED = "_cron_policy_pin_homes"


class ConfigError(Exception):
    pass


def _disabled() -> bool:
    return os.environ.get("CRON_POLICY_PIN_DISABLE", "").strip().lower() in {"1", "true", "yes", "on"}


def _is_word_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(w, str) for w in value)


def load_config() -> Dict[str, Any]:
    """Load and validate the policy. Raises ConfigError on any problem."""
    path = os.environ.get("CRON_POLICY_PIN_CONFIG") or _DEFAULT_CONFIG
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"policy not readable ({path}): {exc}") from exc
    if not isinstance(cfg, dict) or not isinstance(cfg.get("classes"), dict):
        raise ConfigError("policy needs an object with 'classes'")
    for key in ("A", "B", "C"):
        c = cfg["classes"].get(key)
        if not isinstance(c, dict) or not all(
                isinstance(c.get(f), str) and c[f].strip() for f in ("model", "reasoning_effort")):
            raise ConfigError(f"class {key} needs model and reasoning_effort")
    if not isinstance(cfg.get("provider"), str) or not cfg["provider"].strip():
        raise ConfigError("provider missing")
    if cfg.setdefault("default_class", "B") not in ("A", "B", "C"):
        raise ConfigError("default_class must be A, B or C")
    if not isinstance(cfg.setdefault("a_max_prompt_chars", 800), int):
        raise ConfigError("a_max_prompt_chars must be an integer")
    keywords = cfg.setdefault("keywords", {})
    if not isinstance(keywords, dict) or not all(
            _is_word_list(keywords.setdefault(k, [])) for k in ("A", "B", "C")):
        raise ConfigError("keywords must map A, B and C to lists of words")
    for key in ("risk", "monitor_name_words", "allowed_model_patterns", "denied_model_patterns"):
        if not _is_word_list(cfg.setdefault(key, [])):
            raise ConfigError(f"{key} must be a list of strings")
    for pattern in cfg["allowed_model_patterns"] + cfg["denied_model_patterns"]:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ConfigError(f"invalid regex {pattern!r}: {exc}") from exc
    return cfg


def has_placeholders(cfg: Dict[str, Any]) -> bool:
    values = [cfg["provider"]] + [cfg["classes"][k]["model"] for k in ("A", "B", "C")]
    return any(_PLACEHOLDER in v for v in values)


def model_violation(cfg: Dict[str, Any], model: Any) -> Optional[str]:
    """None if the model is fine, otherwise a short reason."""
    m = str(model or "").strip()
    if not m:
        return None
    if any(re.search(p, m, re.IGNORECASE) for p in cfg["denied_model_patterns"]):
        return "denied"
    allowed = cfg["allowed_model_patterns"]
    if allowed and not any(re.search(p, m, re.IGNORECASE) for p in allowed):
        return "not_allowed"
    return None


def _hit(words: List[str], text: str) -> Optional[str]:
    """First word that occurs at the start of a word in text ('code' does not hit 'hardcoded')."""
    for word in words:
        w = word.strip().casefold()
        if w and re.search(r"(?<!\w)" + re.escape(w), text):
            return w
    return None


def classify(cfg: Dict[str, Any], job: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """Return (class, reason). Class None means: do not pin (script job).

    Order: C > monitor gate B > risk word or B word B > A (A word in the name and a short
    prompt) > default_class.
    """
    if job.get("no_agent"):
        return None, "no_agent"
    name = str(job.get("name") or "").casefold()
    prompt = str(job.get("prompt") or "").casefold()
    kw = cfg["keywords"]
    hit = _hit(kw["C"], name)
    if not hit and not _hit(cfg["monitor_name_words"], name):
        hit = _hit(kw["C"], prompt)
    if hit:
        return "C", f"keyword_C:{hit}"
    if job.get("monitor_script") or job.get("monitor_url"):
        return "B", "monitor_gate"
    hit = _hit(cfg["risk"], name) or _hit(cfg["risk"], prompt)
    if hit:
        return "B", f"risk:{hit}"
    hit = _hit(kw["B"], name) or _hit(kw["B"], prompt)
    if hit:
        return "B", f"keyword_B:{hit}"
    hit = _hit(kw["A"], name)
    if hit and len(prompt) <= cfg["a_max_prompt_chars"]:
        return "A", f"keyword_A:{hit}"
    return cfg["default_class"], "default"


def missing_fields(cfg: Dict[str, Any], cls: str, job: Dict[str, Any]) -> Dict[str, str]:
    """The fields to fill. Model and provider only together and not for a job with its own
    base_url, so that a policy provider never ends up next to a foreign model or endpoint."""
    target = cfg["classes"][cls]
    updates: Dict[str, str] = {}
    if not any(job.get(f) for f in ("model", "provider", "base_url")):
        updates.update(model=target["model"], provider=cfg["provider"])
    if not job.get("reasoning_effort"):
        updates["reasoning_effort"] = target["reasoning_effort"]
    return updates


def _home() -> str:
    """Home of the active profile: one process can serve several."""
    try:
        from hermes_constants import get_hermes_home
        return str(get_hermes_home())
    except ImportError:
        return os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")


def _log_path() -> str:
    return os.environ.get("CRON_POLICY_PIN_LOG") or os.path.join(_home(), "logs", "cron_policy_pin.log")


def _log(event: str, **fields: Any) -> None:
    """Append one JSONL line. Never pass prompts in. A write error is not fatal."""
    try:
        path = _log_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, **fields}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:
        logger.warning("cron-policy-pin: log not writable: %s", exc)


# Thin wrappers so that tests can run without the Hermes package.
def _get_job(job_id: str) -> Optional[Dict[str, Any]]:
    from cron.jobs import get_job
    return get_job(job_id)


def _update_job(job_id: str, updates: Dict[str, Any]) -> Any:
    from cron.jobs import update_job
    return update_job(job_id, updates)


def _on_pre_tool_call(tool_name: str = "", args: Any = None, **_: Any) -> Optional[Dict[str, str]]:
    """Block create/update with an explicit model the policy rules out."""
    if tool_name != _TOOL or _disabled() or not isinstance(args, dict):
        return None
    if args.get("action") not in ("create", "update") or not args.get("model"):
        return None
    try:
        cfg = load_config()
        why = None if has_placeholders(cfg) else model_violation(cfg, args["model"])
        if why is None:
            return None
        _log("reject", action=args["action"], model=str(args["model"]), reason=why,
             name=str(args.get("name") or "")[:80])
        pins = ", ".join(f"{k}: {cfg['classes'][k]['model']}" for k in ("A", "B", "C"))
        return {"action": "block", "message": (
            f"cron-policy-pin: model '{args['model']}' is not allowed by the model policy. "
            f"Leave the model out, the policy then sets it. Classes: {pins}.")}
    except Exception as exc:
        logger.warning("cron-policy-pin: pre hook error, fail-open: %s", exc)
        return None


def _successful(result: Any) -> Dict[str, Any]:
    """The tool result as a dict, empty unless the call succeeded."""
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return {}
    return result if isinstance(result, dict) and result.get("success") else {}


def _on_post_tool_call(tool_name: str = "", args: Any = None, result: Any = None, **_: Any) -> None:
    """After a successful create: pin the job, or note a proposal that is stored later."""
    if tool_name != _TOOL or _disabled() or not isinstance(args, dict) or args.get("action") != "create":
        return
    created = _successful(result)
    if created.get("job_id"):
        _pin_job(str(created["job_id"]))
    elif created.get("proposed"):
        name = str(created.get("name") or "")[:80]
        if _covers_proposals():
            _log("proposed", name=name)
        else:
            logger.warning("cron-policy-pin: proposed job %r will not be pinned when it is saved", name)
            _log("proposal_not_covered", name=name)


def _pin_job(job_id: str) -> None:
    """Fill the missing fields of a stored job. Never raises."""
    if _disabled():
        return
    try:
        cfg = load_config()
        if has_placeholders(cfg):
            logger.warning("cron-policy-pin: policy.json still has %s* placeholders, job %s not pinned",
                           _PLACEHOLDER, job_id)
            _log("not_configured", job_id=job_id)
            return
        job = _get_job(job_id)
        if not job:
            _log("job_not_found", job_id=job_id)
            return
        cls, reason = classify(cfg, job)
        base = {"job_id": job_id, "name": str(job.get("name") or "")[:80], "class": cls, "reason": reason}
        if cls is None:
            _log("skip", **base)
            return
        why = model_violation(cfg, job.get("model"))
        if why:  # e.g. the job was locked to the main model: report it, do not change it silently
            logger.warning("cron-policy-pin: job %s uses model %s outside the policy (%s)",
                           job_id, job.get("model"), why)
            _log("violation", model=str(job.get("model")), violation=why, **base)
            return
        updates = missing_fields(cfg, cls, job)
        if not updates:
            _log("noop", **base)
            return
        _update_job(job_id, updates)
        _log("pinned", set=updates, **base)
    except ConfigError as exc:
        logger.warning("cron-policy-pin: policy invalid, job %s not pinned: %s", job_id, exc)
        _log("config_error", job_id=job_id, error=str(exc)[:200])
    except Exception as exc:
        logger.warning("cron-policy-pin: job %s not pinned, fail-open: %s", job_id, exc)
        _log("error", job_id=job_id, error=str(exc)[:200])


def _home_key() -> str:
    return os.path.realpath(_home())


def _covers_proposals() -> bool:
    """True when the function that stores confirmed proposals is wrapped for this profile."""
    try:
        from tools import cronjob_turn_proposals as proposals
        return _home_key() in getattr(proposals._save, _WRAPPED, {})
    except Exception:
        return False


def _wrap_proposal_save() -> Optional[Callable[[], None]]:
    """Pin confirmed proposals of this profile right after Hermes stored them. Returns the undo.

    The wrapper exists once per process and finds the plugin of the active profile by its home,
    so a profile without the plugin is left alone and a reload does not stack wrappers."""
    try:
        from tools import cronjob_turn_proposals as proposals
    except ImportError:  # no Hermes, or a release that stores every job inside the tool call
        logger.debug("cron-policy-pin: this Hermes has no proposed cron jobs")
        return None
    try:
        original = proposals._save
        homes: Optional[Dict[str, Callable[[str], None]]] = getattr(original, _WRAPPED, None)
        if homes is None:
            homes = {}

            @functools.wraps(original)
            def save(*args: Any, **kwargs: Any) -> Any:
                job_id = original(*args, **kwargs)
                try:
                    pin = homes.get(_home_key())
                    if job_id and pin:
                        pin(str(job_id))
                except Exception as exc:
                    logger.warning("cron-policy-pin: proposed job not pinned, fail-open: %s", exc)
                return job_id

            setattr(save, _WRAPPED, homes)
            proposals._save = save
        home, pin_job = _home_key(), _pin_job
        homes[home] = pin_job
    except Exception as exc:
        logger.warning("cron-policy-pin: proposed cron jobs will not be pinned: %s", exc)
        return None

    def undo() -> None:
        if homes.get(home) is pin_job:
            del homes[home]
    return undo


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("post_tool_call", _on_post_tool_call)
    undo = _wrap_proposal_save()
    if undo is not None and hasattr(ctx, "on_unload"):
        ctx.on_unload(undo)
