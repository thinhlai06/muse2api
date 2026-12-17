"""Offline regression for per-account isolation and same-account warm reuse in quota()."""
import importlib.util
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

sys.modules["cdp"] = SimpleNamespace(CDP=object, http_json=lambda *args, **kwargs: {})
engine_path = (Path(sys.argv[1]) if len(sys.argv) > 1
               else Path(__file__).resolve().parents[1] / "engine.py")
spec = importlib.util.spec_from_file_location("candidate_engine", engine_path)
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)

instance = engine.MuseEngine.__new__(engine.MuseEngine)
instance._local = threading.local()
instance._contexts_lock = threading.Lock()
instance._idle_sessions = {}
instance.proxy_resolver = None
instance.browser = object()
instance.page = None
instance.current_context_id = None
instance.current_acc_id = None

opened = []
closed = []
payloads = iter([
    """Usage
Free plan
Weekly limit resets on Oct 17
2% used
Additional tokens
Never expires
0% used (8B tokens left)""",
    """Usage
Free plan
Weekly limit resets on Oct 17
24% used
Additional tokens
Never expires
0% used (1B tokens left)""",
    """Usage
Free plan
Weekly limit resets on Oct 17
2% used
Additional tokens
Never expires
0% used (8B tokens left)""",
])


class Page:
    def __init__(self, quota):
        self.quota = quota

    def js(self, script):
        if script == instance._QUOTA_DIALOG_JS:
            return self.quota
        if script == instance._DIALOG_OPEN_JS:
            return False
        return '{"x": 1, "y": 2}'

    def send(self, *args, **kwargs):
        pass


def ensure(cookies, expires, account_id=None, use_pool=True):
    if instance.page is not None and instance.current_acc_id == account_id and use_pool:
        return instance.page
    assert instance.page is None, "quota reused a different account's page"
    opened.append(account_id)
    instance.page = Page(next(payloads))
    instance.current_acc_id = account_id
    instance._ensure_local().proxy_config = None
    instance._ensure_local().cookie_sig = instance._cookie_sig(cookies)
    return instance.page


def close():
    if instance.page is not None:
        closed.append(instance.current_acc_id)
    instance.page = None
    instance.current_acc_id = None


instance.ensure_page = ensure
instance._close_page = close
instance._click_point = lambda x, y: None
with patch("time.sleep"):
    qa1 = instance.quota({"hatch_sess": "a"}, account_id="account-a")
    qa1_warm = instance.quota({"hatch_sess": "a"}, account_id="account-a")
    qb = instance.quota({"hatch_sess": "b"}, account_id="account-b")
    qa2 = instance.quota({"hatch_sess": "a"}, account_id="account-a")

# Same-account second read reused account-a; switching accounts always closed previous page first.
assert opened == ["account-a", "account-b", "account-a"], f"unexpected opens: {opened}"
assert closed == ["account-a", "account-b"], f"unexpected closes: {closed}"
assert qa1["weekly_used_pct"] == qa1_warm["weekly_used_pct"] == qa2["weekly_used_pct"] == 2
assert qa1["extra_left"] == qa2["extra_left"] == "8B tokens left"
assert qb["weekly_used_pct"] == 24 and qb["extra_left"] == "1B tokens left"
print("PASS: quota isolates distinct accounts and reuses warm same-account pages")
