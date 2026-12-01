"""Accounts and roles: the data server's configuration (docs/v4-interfaces.md §9.3; FR-93, FR-102, FR-113, FR-114).

DEMO CREDENTIALS (PR-07). These accounts and passwords exist only in the demonstrator. They are
labelled as such wherever they appear, and a developed system never ships or pre-populates
credentials (FR-102). The same table is in ``web/src/standin/accounts.ts``.

Roles are fixed at installation (FR-114). The owner assigns them through the admin stub (§13.5);
the server reads the assignment on every request, so a change takes effect on the next request
(FR-116, D-151).

**Projects** (FROST-Server's Projects plugin, §9.3). Every Thing belongs to one or more Projects; an
account reads a Thing when one of its Projects is public, or when it holds a role in one of them, and
creates under a Thing only when it holds ``create`` in one of them. A role here maps onto *project
roles*, worked out on every request from the account's current role, as the configured FROST holds
them in its ``UserProjectRoles`` (``deploy/frost/configure.py`` writes the same table):

* ``public`` (public): the platform, Models, the feature of interest; nobody creates there;
* ``sensors`` (public): the bow and stern sensors; ``svc-importer`` creates;
* ``emissions-sensors`` (private): the CO₂ analysers; ``svc-importer`` creates; CO₂ readers read;
* ``importer`` (public): the CSV importer; ``svc-importer`` creates; every user sends it tasks;
* ``model-{m}`` (public): model ``m``; ``svc-{m}`` creates; every user sends it tasks;
* ``model-{m}-restricted`` (private): its outputs derived from CO₂ and its CO₂ commands; ``svc-{m}``
  creates; CO₂ readers read and send it tasks;
* ``workspace-{u}`` (private): user ``u``'s data of interest; ``u`` creates and reads.

A service account with CO₂ also holds FROST's global ``read`` role, which reads every Thing. Every account
holds ``user`` (FROST is set to need it to read or create at all, so that the global ``read`` and ``create``
roles stay unused) and ``obspropcreate`` (ObservedProperties belong to no Project). A new Sensor or Actuator names
its Thing's Projects (FROST's rule for them).
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass

OWNER, EMISSIONS, WEATHER = "owner", "viewer-emissions", "viewer"
SERVICE, SERVICE_NO_CO2 = "service", "service-no-co2"
ROLES = {
    OWNER: "Owner",
    EMISSIONS: "Viewer with emissions",
    WEATHER: "Viewer (weather only)",
    SERVICE: "Service (reads CO₂)",
    SERVICE_NO_CO2: "Service (no CO₂)",
}
# What the control action set-role may be given: a role's name or its label.
ROLE_ALIASES = {**{k: k for k in ROLES}, **{v.lower(): k for k, v in ROLES.items()},
                "emissions": EMISSIONS, "weather": WEATHER, "weather-only": WEATHER, "viewer-weather": WEATHER}
CO2_ROLES = {OWNER, EMISSIONS, SERVICE}

SERVICE_PASSWORD = "svc-demo"


@dataclass
class Account:
    user: str
    password: str
    role: str
    kind: str  # user | service
    component: str  # who it is in the architecture view: client, importer, models

    @property
    def co2(self) -> bool:
        return self.role in CO2_ROLES


def _accounts() -> dict[str, Account]:
    a = [
        Account("owner", "demo-owner", OWNER, "user", "client"),
        Account("friend", "demo-friend", WEATHER, "user", "client"),
        Account("analyst", "demo-analyst", EMISSIONS, "user", "client"),
        Account("svc-importer", SERVICE_PASSWORD, SERVICE, "service", "importer"),
        Account("svc-data-cleanse", SERVICE_PASSWORD, SERVICE, "service", "models"),
        Account("svc-summaries", SERVICE_PASSWORD, SERVICE, "service", "models"),
        Account("svc-analysis", SERVICE_PASSWORD, SERVICE, "service", "models"),
        Account("svc-new-model-1", SERVICE_PASSWORD, SERVICE_NO_CO2, "service", "models"),
        Account("svc-new-model-2", SERVICE_PASSWORD, SERVICE_NO_CO2, "service", "models"),
    ]
    return {x.user: x for x in a}


USERS = ("owner", "friend", "analyst")
MODEL_SERVICES = ("svc-data-cleanse", "svc-summaries", "svc-analysis", "svc-new-model-1", "svc-new-model-2")
DEMO_PASSWORDS = sorted({a.password for a in _accounts().values()})


def parse_basic(header: str | None) -> tuple[str, str] | None:
    """(user, password) from an ``Authorization: Basic`` header, or None."""
    if not header or header[:6].lower() != "basic ":
        return None
    try:
        user, sep, pw = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8").partition(":")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    return (user, pw) if sep else None


class Accounts:
    """The server's account table and user-to-role assignment. Kept across restarts."""

    def __init__(self):
        self.by_user = _accounts()

    def authenticate(self, header: str | None) -> Account | None:
        """The account named by an ``Authorization: Basic`` header, or None (401)."""
        up = parse_basic(header)
        if up is None:
            return None
        a = self.by_user.get(up[0])
        return a if a is not None and a.password == up[1] else None

    def set_role(self, user: str, role: str) -> Account:
        if user not in self.by_user:
            raise ValueError(f"unknown account {user!r}")
        a = self.by_user[user]
        r = ROLE_ALIASES.get(str(role).strip().lower()) or ROLE_ALIASES.get(str(role).strip())
        if r is None:
            raise ValueError(f"unknown role {role!r}; roles are {', '.join(ROLES)}")
        if (a.kind == "user") == (r in (SERVICE, SERVICE_NO_CO2)):
            raise ValueError(f"{user} is a {a.kind} account; role {r} is not for it")
        a.role = r  # read on every request: it takes effect on the next one (FR-116, D-151)
        return a

    def role_of(self, user: str) -> str | None:
        a = self.by_user.get(user)
        return a.role if a else None

    def state(self) -> list[dict]:
        return [{"user": a.user, "role": a.role, "kind": a.kind, "label": ROLES[a.role]} for a in self.by_user.values()]


def may_read_co2(role: str | None) -> bool:
    return role in CO2_ROLES


MODELS = tuple(u[4:] for u in MODEL_SERVICES)  # data-cleanse, summaries, analysis, new-model-1, new-model-2


def projects() -> list[tuple[str, bool, str]]:
    """The server's Projects, as its configuration makes them: (name, public, description)."""
    out = [("public", True, "The platform, Models and the feature of interest"),
           ("sensors", True, "The bow and stern sensors"),
           ("emissions-sensors", False, "The CO₂ analysers (restricted, FR-93)"),
           ("importer", True, "The CSV importer")]
    for m in MODELS:
        out.append((f"model-{m}", True, f"The model {m}"))
        out.append((f"model-{m}-restricted", False, f"The model {m}: outputs derived from CO₂ (restricted, FR-112)"))
    out += [(f"workspace-{u}", False, f"Data of interest saved by {u} (FR-94)") for u in USERS]
    return out


def project_roles(acct: Account, project: str) -> set[str]:
    """The roles an account holds in a Project, from its current role (FR-116: read on every request)."""
    co2 = acct.role in CO2_ROLES
    user = acct.kind == "user"
    if project == "sensors":
        return {"create"} if acct.user == "svc-importer" else set()
    if project == "emissions-sensors":
        return {"create", "read"} if acct.user == "svc-importer" else {"read"} if co2 else set()
    if project == "importer":
        return {"create"} if acct.user == "svc-importer" else {"taskcreate"} if user else set()
    if project.startswith("workspace-"):
        return {"create", "read"} if user and project == f"workspace-{acct.user}" else set()
    if project.startswith("model-"):
        restricted = project.endswith("-restricted")
        m = project[len("model-"):-len("-restricted")] if restricted else project[len("model-"):]
        if acct.user == f"svc-{m}":
            return {"create", "read"}
        if restricted:
            return {"read", "taskcreate"} if user and co2 else {"read"} if co2 else set()
        return {"taskcreate"} if user else set()
    return set()


def global_roles(acct: Account) -> set[str]:
    """FROST's global roles: every account logs in (``user``) and may add ObservedProperties (``obspropcreate``:
    FROST keeps them outside Projects, so no project role allows it); a service account with CO₂ reads everything."""
    base = {"user", "obspropcreate"}
    return base | {"read"} if acct.role == SERVICE else base


def basic(user: str, password: str) -> str:
    """The Authorization header value for an account."""
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def service_header(user: str) -> str:
    return basic(user, SERVICE_PASSWORD)


def password_of(user: str) -> str:
    return _accounts()[user].password
