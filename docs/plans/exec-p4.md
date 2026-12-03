# exec-p4: email authenticity, blocklist and signed owner proof (Phase 4 of the owner-approved redesign)

Master design (scope, owner decisions a-c): `C:\Users\Dell\.claude\plans\the-scaffolding-around-the-snappy-tide-of-d869ea2a-1781-4093-840c-40168db062fb.md` (Phase 4).
Builds on: docs/plans/exec-p3.md (P3 owner decisions and contracts apply unchanged), docs/reviews/exec-p3.md.
Rules: AGENTS.md 3, 5, 9, 10, 12, 13, 14, 15 (1-15 unchanged), docs/SPEC.md section 7.

## CONTRACT CHANGES FOR THE OWNER TO APPROVE (nothing is edited yet)
Every new field has a default, so old rows, old outbox JSON and existing fakes load unchanged.
1. `contracts/tools.py`: `MailMessage` gains `auth`, `auth_detail`, `reply_to`; new `OwnerProof`; `OwnerInbound.proof`; `MailLabel` gains `"backoffice/blocked"`.
2. `contracts/pipeline.py`: `InboundItem` gains `auth`, `auth_detail`, `reply_to` (the pipeline never sees a `MailMessage`, so the result has to ride on the item; this is not in the master design).
3. `contracts/llm_steps.py`: `Flag` gains `"unverified_sender"`.
4. `contracts/gates.py`: `FORCE_OWNER_FLAGS` gains it; the "labelled spam stays ignored" exemption excludes it; pure helpers `normalise_address`, `normalise_entry`, `blocked_by`, `is_trusted_sender`.
5. `contracts/config.py`: `BusinessConfig.blocklist`; `blocklist` joins `SETUP_FIELDS`; new `DRAFT_FORBIDDEN` (a draft can never touch it).
6. `contracts/actions.py`: typed `Provenance` (string-compatible); `ActionKindName` gains `blocklist_change`, `service_switch`; their args models; two `POLICY` entries; `OWNER_ORIGINS` and `needs_owner_proof()`; `ApprovedAction` gains three display fields.
7. `config/business.example.yaml`: one line `blocklist: []`.
8. Nothing in `contracts/db.py` changes (blocklist rides on the existing config store and ConfigVersion).

Deviations from the master design (each justified in section 9, owner to confirm):
- D1. `mint_proof` is used ONLY in `app.py`, not in `channels/`.
- D2. The proof lives on `Ctx` (filled from a context variable), not inside `Action.provenance`.
- D3. Nonces are kept in memory, not in kv.
- D4. `from_me` comes from Gmail's `SENT` label, with auth pass as the fallback, not "only when auth passed".
- D5. The loop guard in `list_unread` stops silently dropping a forged business-address email.
- D6. The `unverified_sender` flag never turns an ignored spam into an owner card, and never triggers the complaint holding reply.

## Owner decisions (recorded, from the master design)
- (a) An email that fails authentication is flagged "unverified sender". The agent never acts or replies alone on it; the owner gets a card.
- (b) Blocklist: the agent never replies to no-reply-type addresses; the owner can add and remove blocked addresses and domains (chat and monitor), applied immediately with no draft round (a deliberate, owner-only exception to the rule 14 draft step).
- (c) A signed proof per owner command: the verified edge stamps each command with a short-lived in-process HMAC proof; the executor refuses owner/web actions without a valid one.

- APPROVED by the owner (all deviations and open questions, as recommended): D1 mint only in `app.py`; D2 proof on `Ctx` via a context variable, not in `Provenance`; D3 nonces in memory; D4 `from_me` from the SENT label; D5 a forged business-address email becomes a card; D6 spoofed spam stays ignored and a spoofed complaint gets no holding reply; Q5 `blocklist` is a SETUP_FIELD and drafts cannot touch it; Q6 built-in no-reply patterns cannot be unblocked and the owner cannot block their own address/domain or known contacts; Q7 pause needs the proof; Q9 the service switch is web-only. Contracts applied (section 1).
- LEAD-APPLIED DEFECT FIX (no interface change): `contracts/gates.py is_trusted_sender` no longer trusts a whole domain for shared free-mail providers (`SHARED_MAIL_DOMAINS`: gmail.com, yahoo.com, outlook.com, etc., fixed list); there only an exact address match counts. Custom domains keep domain matching. The blocklist "own address" refusal (`_h_blocklist`) uses the same function, so `@gmail.com` is still refused (the business's own gmail address would be blocked by it) but a specific other gmail address can be blocked.

## Goal
Close two trust holes. (1) The agent no longer trusts a forged `From` header. (2) Core no longer trusts any caller that claims to be the owner: authority comes from a proof minted only after the Telegram secret, the Twilio signature, or the signed-in web session passed. Add a no-reply/blocklist so the agent never writes to machines or blocked senders.

---

## 1. Proposed contract code

### 1.1 `contracts/tools.py`
```python
MailAuth = Literal["pass", "fail", "none"]


class MailMessage(BaseModel):
    ...                                        # existing fields unchanged
    from_me: bool = False
    # exec-p4: Gmail's own verdict on the From header (see section 2). "none" = no usable header, never "pass" by default.
    auth: MailAuth = "none"
    auth_detail: str = Field("", max_length=200)   # built from parsed tokens only, e.g. "dmarc=pass dkim=pass(shop.example)"
    reply_to: str = ""                             # parsed Reply-To address, lower case. Shown to the owner, NEVER a recipient (rule 3)


MailLabel = Literal[
    ...,                                       # existing labels unchanged
    "backoffice/blocked",                      # exec-p4
]


class OwnerProof(BaseModel):
    """Minted by core.proof.mint_proof() only, after an edge check passed. The MAC covers channel|subject|issued_at|nonce
    with a per-process random key, so a proof never survives a restart and cannot be forged or edited."""
    model_config = ConfigDict(frozen=True)
    channel: Literal["telegram", "twilio", "web"]
    subject: str                               # telegram: "telegram:<id>", twilio: "whatsapp:+...", web: "web:owner"
    issued_at: datetime                        # tz-aware UTC, wall clock (never the demo clock)
    nonce: str = Field(min_length=16, max_length=64)
    mac: str = Field(min_length=64, max_length=64)   # hex HMAC-SHA256


class OwnerInbound(BaseModel):
    ...                                        # existing fields unchanged
    proof: OwnerProof | None = None            # exec-p4: set by app.py after the edge check; parse_inbound never sets it
```
`ConfigDict` is added to the existing pydantic import in this file.

### 1.2 `contracts/pipeline.py`
```python
class InboundItem(BaseModel):
    ...                                        # existing fields unchanged
    auth: Literal["pass", "fail", "none"] = "none"   # exec-p4: copied from MailMessage by scheduler/poll.py; non-email items stay "none"
    auth_detail: str = ""
    reply_to: str = ""
```
Default `none` means the official Trap Pack (which builds `InboundItem` straight from .eml files without the new fields) behaves exactly as today: its senders are not business, owner-domain or known contacts, so no flag fires.

### 1.3 `contracts/llm_steps.py` and `contracts/gates.py`
```python
# llm_steps.py
Flag = Literal[..., "amount_mismatch", "unverified_sender"]

# gates.py
FORCE_OWNER_FLAGS: set[str] = {..., "amount_mismatch", "unverified_sender"}
# in gate(): the spam exemption becomes   not allflags & (FORCE_OWNER_FLAGS - {"injection_attempt", "unverified_sender"})
# so a spoofed spam is still labelled and ignored, not turned into an owner card (D6).

_NOREPLY = re.compile(r"^(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|postmaster|bounces?)(?![a-z0-9])")
_DOMAIN = re.compile(r"[a-z0-9][a-z0-9.-]*\.[a-z0-9-]{2,}")


def normalise_address(raw: str) -> str:
    """One plain address, lower case, +tag removed from the local part ("A+x@Y.com" -> "a@y.com"). "" if it is not one."""
    a = (raw or "").strip().strip("<>").lower()
    if a.count("@") != 1 or any(c.isspace() for c in a):
        return ""
    local, dom = a.split("@")
    local = local.split("+", 1)[0]
    return f"{local}@{dom}" if local and _DOMAIN.fullmatch(dom) else ""


def normalise_entry(raw: str) -> str:
    """A blocklist entry: "x@y.com" or "@y.com" (domain and its subdomains). "" if invalid."""
    e = (raw or "").strip().lower()
    if e.startswith("@"):
        return e if _DOMAIN.fullmatch(e[1:]) else ""
    return normalise_address(e)


def blocked_by(sender: str, cfg: BusinessConfig) -> str:
    """"" = not blocked, else the reason: "no-reply address" or "blocklist: <entry>". Unparseable senders are not blocked here."""
    addr = normalise_address(sender)
    if not addr:
        return ""
    local, dom = addr.split("@")
    if _NOREPLY.match(local):
        return "no-reply address"
    for raw in cfg.blocklist:
        e = normalise_entry(raw)  # tolerate a hand-edited yaml entry
        if e and (e == addr or (e.startswith("@") and (dom == e[1:] or dom.endswith("." + e[1:])))):
            return f"blocklist: {e}"
    return ""


def is_trusted_sender(sender: str, cfg: BusinessConfig) -> bool:
    """The business's own address or domain, an owner email domain, or a known contact (address, or domain when it has no local part)."""
    addr = normalise_address(sender)
    if not addr:
        return False
    dom = addr.split("@")[1]
    for raw in (cfg.contact.email, *cfg.trust.known_contacts, *cfg.trust.owner_email_domains):
        e = normalise_entry(raw if "@" in raw else "@" + raw.strip().lstrip("@"))
        if not e:
            continue
        if e == addr or (e.startswith("@") and (dom == e[1:] or dom.endswith("." + e[1:]))):
            return True
    return bool(normalise_address(cfg.contact.email)) and dom == normalise_address(cfg.contact.email).split("@")[1]
```
A known-contact entry that is a full address matches that address only; one without "@" is a domain. `cfg.contact.email` counts as an address and its domain.

### 1.4 `contracts/config.py`
```python
class BusinessConfig(BaseModel):
    ...
    blocklist: list[str] = []   # exec-p4: "x@y.com" or "@y.com"; the built-in no-reply patterns are code (gates._NOREPLY), not data

SETUP_FIELDS = ("services", "hours", ..., "reminder_hours_before", "blocklist")
# A draft (voice, photo, text) can never write the blocklist (decision b: only an owner blocklist_change does).
DRAFT_FORBIDDEN = {"blocklist"}
assert not set(SETUP_FIELDS) & PROTECTED_PATHS   # unchanged; blocklist is a setup field, not protected
# apply_draft: skip condition becomes  ch.path in PROTECTED_PATHS or ch.path in DRAFT_FORBIDDEN or ch.path not in data
```
**Decision: `blocklist` IS a `SETUP_FIELD`.** Justification:
- `store/config_loader.load_or_seed_config` re-applies only `SETUP_FIELDS` from the stored copy over yaml. A non-setup field would silently reset to the yaml value on every restart, so an owner "block @spam.com" would vanish.
- Being in `SETUP_FIELDS` gives, for free: persistence, `current_config()` merging, `ConfigVersion` before/after history, and "undo".
- `PROTECTED_PATHS` is wrong for it: protected means "never settable by anyone but yaml" and the owner must be able to edit it.
- `DRAFT_FORBIDDEN` keeps the draft path (where photo and transcript text is data, rule 14) away from it. `onboarding/web.py` line ~336 adds the same check to its staging filter.
- Undo restores `last.before[f] for f in SETUP_FIELDS` of the undone version only; every blocklist change writes its own `ConfigVersion` (source `blocklist:add:<entry>` / `blocklist:remove:<entry>`), so "undo" reverts the last change of either kind and never drops older blocks.

### 1.5 `contracts/actions.py`
```python
ProvenanceKind = Literal["none", "gmail", "approval", "approval_edit", "owner_task", "job", "owner", "web", "legacy"]


class Provenance(BaseModel):
    """Where an Action came from. str(p) is byte-identical to the P1-P3 free-text value, so outbox rows, audit rows and
    stored action JSON do not change shape. NO proof here: an Action is persisted and replayed, a proof is per command."""
    model_config = ConfigDict(frozen=True)
    kind: ProvenanceKind = "none"
    ref: str = ""

    def __str__(self) -> str:
        if self.kind == "none":
            return ""
        if self.kind == "approval_edit":
            return f"approval:{self.ref}:edit"
        return self.ref if self.kind == "legacy" else f"{self.kind}:{self.ref}"

    @classmethod
    def parse(cls, s: str) -> "Provenance":
        if not s:
            return cls()
        m = re.fullmatch(r"approval:(\d+):edit", s)
        if m:
            return cls(kind="approval_edit", ref=m[1])
        m = re.fullmatch(r"(gmail|approval|owner_task|job|owner|web):(.*)", s, re.S)
        return cls(kind=m[1], ref=m[2]) if m else cls(kind="legacy", ref=s)   # unknown text never raises: old rows must load


class Action(BaseModel):
    ...
    provenance: Provenance = Field(default_factory=Provenance)
    # accepts the old str form (every existing call site and stored row), serialises back to the same str
    @field_validator("provenance", mode="before")
    @classmethod
    def _prov_in(cls, v): return Provenance.parse(v) if isinstance(v, str) else v
    @field_serializer("provenance")
    def _prov_out(self, v: Provenance) -> str: return str(v)
```
Mapping (every existing value; `str(Provenance.parse(s)) == s` for all, which is a test):

| existing string | kind | ref | origin of the value |
|---|---|---|---|
| `""` (default) | none | `""` | owner_notify, docs_append, owner_intent, scheduler notices |
| `gmail:<message id>` | gmail | message id | act.py, records.py (email origin) |
| `approval:<N>` | approval | `N` | approvals.py approved run |
| `approval:<N>:edit` | approval_edit | `N` | approvals.py Edit reply (executor `_approved` compares `.kind == "approval_edit" and .ref == str(ap.id)`) |
| `owner_task:<N>` | owner_task | `N` | owner_mail.py batch |
| `job:<kind>` | job | `reminder` / `follow_up` ... | proactive.py |
| `owner:confirmed-draft` | owner | `confirmed-draft` | onboarding/apply.py (origin `onboarding`) |
| `owner:whatsapp` (old comment, may exist in old rows) | owner | `whatsapp` | old rows |
| `web:<x>` (new in P4) | web | `service_switch`, `blocklist`, `pause` | app.py web actions |
| anything else | legacy | the whole string | old or odd rows, never raises |

Backward compatibility: every `Action(provenance=f"gmail:{id}")` call site keeps working (the validator parses); `action.model_dump_json()` still emits the string; `Action.model_validate_json(old_row)` loads. The only code that reads `.provenance` today is `executor._approved` (one place); it moves to `.kind` / `.ref`. Builders may switch call sites to `Provenance(kind=..., ref=...)` but nothing requires it.

```python
class BlocklistChangeArgs(_Args):
    kind: Literal["blocklist_change"] = "blocklist_change"
    op: Literal["add", "remove"]
    entry: str = Field(max_length=254)        # normalised by the validator below; invalid = refused at construction

    @field_validator("entry")
    @classmethod
    def _norm(cls, v: str) -> str:
        e = normalise_entry(v)                # `from .gates import normalise_entry` (no cycle: gates imports config/db/llm_steps/pipeline/tools only)
        if not e:
            raise ValueError("not an address or @domain")
        return e


class ServiceSwitchArgs(_Args):
    kind: Literal["service_switch"] = "service_switch"
    service: Literal["gmail", "calendar", "sheets", "docs"]
    on: bool


ActionKindName = Literal[..., "config_change", "blocklist_change", "service_switch"]
ActionArgs = Annotated[Union[..., ConfigChangeArgs, BlocklistChangeArgs, ServiceSwitchArgs], Field(discriminator="kind")]

# Which origins act for the owner and therefore need a valid OwnerProof (section 3). owner_notify is exempt: it only SENDS to the owner.
OWNER_ORIGINS: frozenset[Origin] = frozenset({"owner", "web", "onboarding"})

def needs_owner_proof(action: "Action") -> bool:
    return action.origin in OWNER_ORIGINS and action.kind != "owner_notify"

POLICY = {
    ...,
    # a small, reversible, owner-only rule: applied at once, no draft round (decision b). Set semantics = idempotent, so no outbox row.
    "blocklist_change": Policy(tier="reversible", origins=_OW, autonomy=None, pause_blocked=False, rate_limited=False,
                               checks=(), outbox=False),
    # web only: the Google on/off switch has no chat command. Must work while paused (it never sends).
    "service_switch": Policy(tier="reversible", origins=frozenset({"web"}), autonomy=None, pause_blocked=False,
                             rate_limited=False, checks=(), outbox=False),
}

class ApprovedAction(BaseModel):
    ...                                        # exec-p3 fields unchanged
    auth: str = "none"                         # exec-p4: shown on the card from the STORED action (the P3 rule: card text never reads payload)
    auth_detail: str = ""
    reply_to_header: str = ""                  # the Reply-To address, display only
```
Import note: checked today, `gates.py` imports only config, db, llm_steps, pipeline and tools (none imports `actions`), so `actions.py` can import `normalise_entry` from `gates.py`. If a cycle appears when the contracts are applied, the architect moves the pure address helpers into a new `contracts/addresses.py` and `gates.py` re-exports them.

### 1.6 What is added on `Ctx` (core/executor.py, core-builder, not a contract)
```python
proof: OwnerProof | None = field(default_factory=lambda: proof_mod.current())
```
Nothing else. `core/proof.py` (new, section 3) owns a `ContextVar` set by `proof.scope(...)`; a `Ctx` built anywhere under an owner command (the approvals module, onboarding, owner_mail, owner_intent, fan-out sub-contexts, `execute()` with `ctx=None`) picks the command's proof up with no call-site changes. Code running outside a command (scheduler, email pipeline, a thread started elsewhere) sees `None`, which is exactly "no authority".

---

## 2. Authentication-Results parsing (integrations-builder; new pure function `tools/mail_auth.py`)

`parse_auth(msg: email.message.Message, from_addr: str) -> tuple[Literal["pass","fail","none"], str]` called by `GmailClient._parse` (which also fills `reply_to`).

### 2.1 Which header counts
1. `msg.get_all("Authentication-Results", [])` returns the headers in raw order, topmost first. Gmail prepends its own header on receipt, so the topmost `mx.google.com` header is Gmail's. Everything below it was already in the message when it arrived and is attacker-controlled.
2. Take only the FIRST header whose authserv-id is exactly `mx.google.com` (case-insensitive). The authserv-id is the first whitespace token before the first `;` (RFC 8601 allows an optional version number after it, ignore it). `mx.google.com.evil.example` or `mx.google.com@x` do not match.
3. No such header: `("none", "no Gmail authentication header")`. Other hops' headers are ignored entirely.
4. Cap the header at 2000 characters before parsing. Treat the header as data; build `auth_detail` from parsed tokens only (never echo raw text).

### 2.2 Parsing the header
- Unfold whitespace; remove parenthesised comments `\([^()]*\)` repeatedly until none remain (comments carry text like `domain of x designates ...`; a forged `(dmarc=pass)` inside a comment must not count).
- Split on `;`, drop the authserv-id element. Each remaining element `method=result [ptype.prop=value ...]`, methods and results lower-cased.
- Gmail writes `header.i=@domain` for DKIM (often not `header.d`): the DKIM signing domain is `header.d` if present, else `header.i` with everything up to the last `@` removed. SPF domain is the part after the last `@` of `smtp.mailfrom` (or the value itself if it has no `@`). `dmarc` uses `header.from`.
- Several `dkim=` elements are normal (several signatures): keep a list.

### 2.3 Alignment
`F` = the From address domain, lower case (from `parseaddr`; `Bob@Shop.Example` gives `shop.example`). A signing or envelope domain `D` is aligned when both contain a dot and `D == F`, or `F` ends with `"." + D`, or `D` ends with `"." + F` (relaxed alignment, either side a subdomain). `shortcut: no public-suffix list; Gmail's own dmarc=pass already did the organisational-domain work, so this check only matters for the dkim-only and spf-only routes, where nobody holds a key for a bare "co.uk"; upgrade to a PSL if a real case appears.`

### 2.4 Mapping, in this order (first hit wins)
1. `dmarc=fail` -> **fail**.
2. `dmarc=pass` -> **pass**. (`dmarc=bestguesspass`, `none`, `temperror`, `permerror` are not a pass.)
3. Any `dkim=pass` with an aligned domain -> **pass**.
4. `spf=pass` with an aligned `smtp.mailfrom` domain -> **pass**.
5. `spf` in {`fail`, `softfail`} AND at least one `dkim=fail` AND no `dkim=pass` -> **fail**.
6. Otherwise -> **none** (including a pass that is not aligned, neutral, none, temperror).

`auth_detail`: `"dmarc=pass dkim=pass(shop.example) spf=pass(shop.example)"` style, only the methods present, max 200 characters.

### 2.5 `from_me`, loop guard, Reply-To (same file, `tools/gmail.py`)
- `reply_to` = `parseaddr(msg.get("Reply-To",""))[1].lower()`.
- `get_thread` sets `from_me = sender == me and ("SENT" in raw.get("labelIds", []) or m.auth == "pass")`. A forged business-address email lands in INBOX (no SENT label) and fails or lacks auth, so it is not shown as "business" (`pipeline._history`) (D4).
- `list_unread` loop guard: skip a message only when `sender == me and ("SENT" in labelIds or auth == "pass")` (genuine mail from ourselves, as today). A message with `sender == me`, not in SENT and `auth != "pass"` is passed on, so `decide()` flags it `unverified_sender` and the owner sees a card instead of the mail disappearing (D5).

### 2.6 Test fixtures (the tester stores them under `tests/fixtures/auth_results/` as raw header blocks; From domain `shop.example` unless noted)
```
# A  dmarc pass                                                  -> pass   "dmarc=pass dkim=pass(shop.example) spf=pass(shop.example)"
Authentication-Results: mx.google.com;
       dkim=pass header.i=@shop.example header.s=s1 header.b=AbC123;
       spf=pass (google.com: domain of bob@shop.example designates 203.0.113.5 as permitted sender) smtp.mailfrom=bob@shop.example;
       dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=shop.example

# B  dkim aligned only (subdomain signer), no dmarc line           -> pass
Authentication-Results: mx.google.com; dkim=pass header.i=@mail.shop.example header.s=s1; spf=neutral smtp.mailfrom=bob@other.example

# C  spf aligned only, dkim none                                   -> pass
Authentication-Results: mx.google.com; dkim=none; spf=pass (google.com: domain of bob@shop.example designates 203.0.113.5 as permitted sender) smtp.mailfrom=bob@shop.example

# D  dmarc fail (a dkim pass for another domain does not rescue it) -> fail
Authentication-Results: mx.google.com; dkim=pass header.i=@esp-mail.example; spf=softfail smtp.mailfrom=bounce@esp-mail.example; dmarc=fail (p=REJECT sp=REJECT dis=NONE) header.from=shop.example

# E  spf and dkim both fail, no dmarc                              -> fail
Authentication-Results: mx.google.com; dkim=fail header.i=@shop.example header.s=s1; spf=fail smtp.mailfrom=bob@shop.example

# F  passes, but not aligned with From, no dmarc                   -> none
Authentication-Results: mx.google.com; dkim=pass header.i=@esp-mail.example header.s=s1; spf=pass smtp.mailfrom=bounce@esp-mail.example

# G  no Authentication-Results header at all                       -> none  "no Gmail authentication header"

# H  another hop's header only                                     -> none
Authentication-Results: mx.other-relay.example; dmarc=pass header.from=shop.example

# I1 forged pass BELOW Gmail's real fail: topmost mx.google.com wins -> fail
Authentication-Results: mx.google.com; dmarc=fail header.from=shop.example
Authentication-Results: mx.google.com; dmarc=pass header.from=shop.example

# I2 forged fail below a real pass                                 -> pass (only the topmost counts)
Authentication-Results: mx.google.com; dmarc=pass header.from=shop.example
Authentication-Results: mx.google.com; dmarc=fail header.from=shop.example

# J  look-alike authserv-id                                        -> none
Authentication-Results: mx.google.com.evil.example; dmarc=pass header.from=shop.example

# K  pass hidden in a comment                                      -> none (spf=fail alone is not a "both fail")
Authentication-Results: mx.google.com; spf=fail (domain of bob@shop.example: dmarc=pass dkim=pass) smtp.mailfrom=bob@shop.example

# L  bestguesspass                                                 -> none
Authentication-Results: mx.google.com; dmarc=bestguesspass header.from=shop.example

# M  two signatures, one aligned pass                              -> pass
Authentication-Results: mx.google.com; dkim=fail header.i=@old.example; dkim=pass header.d=shop.example; spf=none

# N  case and folding, From "Bob@Shop.Example"                     -> pass
Authentication-Results: MX.Google.com;
 DMARC=PASS header.from=shop.example

# O  header.d form, unaligned parent-of-nothing                    -> none
Authentication-Results: mx.google.com; dkim=pass header.d=co.uk; spf=none
```
Case O: `co.uk` has a dot, `F` is `shop.example`, so not aligned. The tester also feeds a From whose display name carries an address (`"ceo@shop.example" <evil@x.example>`) and checks the parsed sender and alignment use the real address.

---

## 3. The signed owner proof

### 3.1 Where `mint_proof` lives and who may import it (D1)
- **Defined in** `core/proof.py` (core-builder), together with `accept`, `check`, `scope`, `current`, `ProofError`.
- **Imported (used) ONLY by** `app.py` (runtime-builder). Reason: the three checks are made in `app.py`, not in `channels/`:
  - Telegram: `verify("", {}, X-Telegram-Bot-Api-Secret-Token)` then `is_owner(frm)` at `telegram_webhook` (~1237-1246).
  - Twilio: `verify(base + WEBHOOK_PATH, form, X-Twilio-Signature)` then `is_owner(From)` at `twilio_webhook` (~1215-1220).
  - Web: `_authorize` / `require_api_session` / `require_api_local_session` (and `require_token` for the legacy `/pause` and `/resume`).
  The channel classes only return a bool (`verify_signature`). If a channel minted, any caller of `parse_inbound` could get a proof without any check. Putting the mint in the file that performs the checks makes the allowlist a one-line grep.
- **Enforceable:** a test greps `src/` for `mint_proof`: it may appear only in `core/proof.py` (the definition) and `app.py`. It also asserts no module under `core/`, `channels/`, `tools/`, `onboarding/`, `scheduler/`, `monitor/` mentions it. Tests are exempt (they mint through `tests/fakes.py`).
- **Consequence for integrations-builder:** no proof work in `channels/`. `OwnerChannel` and `parse_inbound` are unchanged; `parse_inbound` never sets `proof`.

### 3.2 `core/proof.py` (core-builder)
```python
PROOF_TTL = timedelta(minutes=10)
WEB_SUBJECT = "web:owner"
_KEY = secrets.token_bytes(32)          # per process, never stored, logged or returned
_accepted: dict[str, float] = {}        # nonce -> expiry (epoch seconds), under _LOCK
_var: ContextVar[OwnerProof | None] = ContextVar("owner_proof", default=None)

def _now() -> datetime: return datetime.now(timezone.utc)   # wall clock ON PURPOSE: demo mode compresses tools.clock, not security time; tests patch this

def mint_proof(channel, subject) -> OwnerProof            # fresh 128-bit nonce (secrets.token_hex(16)), MAC over f"{channel}|{subject}|{issued_at.isoformat()}|{nonce}"
def accept(tools, proof: OwnerProof | None) -> OwnerProof # entry gate; raises ProofError(code); registers the nonce (first use only)
def check(tools, proof: OwnerProof | None) -> str | None  # executor gate; stateless re-verify; returns None when valid, else the refusal code
def scope(proof) -> ContextManager                       # sets and resets the ContextVar
def current() -> OwnerProof | None
```
Verification rules (used by both `accept` and `check`):
1. `proof` present, else `owner_proof_missing`.
2. `hmac.compare_digest(mac, expected)` (same call as `telegram.py:120`), else `owner_proof_bad_mac`. Never raise on a malformed value.
3. `0 <= now - issued_at <= PROOF_TTL` (30 s of future skew tolerated), else `owner_proof_expired`.
4. Subject is the owner: channel `telegram` or `twilio` -> subject starts with `telegram:` / `whatsapp:` AND `tools.owner.is_owner(subject)`; channel `web` -> subject `== WEB_SUBJECT`. Else `owner_proof_subject`.
5. Nonce: `accept` rejects a nonce already in `_accepted` (`owner_proof_replayed`) and otherwise stores it with its expiry, dropping every expired entry in the same call (cleanup; bounded to 10 000 entries, oldest dropped). `check` requires the nonce IS in `_accepted` and not expired (`owner_proof_not_accepted`), so a proof minted but never accepted at an entry point authorises nothing.

**Why in memory and not kv (D3).** The key dies with the process, so every proof dies with it; a kv-persisted nonce set could never be consulted after a restart for a proof that can no longer verify. Persisting would cost a kv write per command and a cleanup job, with no security gain. If the owner prefers kv anyway, the tester's replay test is unchanged and the builder swaps the dict for a single kv JSON key; say so.

**Why accept at the entry and only re-verify in the executor.** One owner command reaches `execute()` many times (approve -> book, label, sheets row, fan-out sub-recipients, notify). Consuming the nonce in every `execute()` would refuse the second call of the same command. So: the nonce is consumed once, at the entry (`handle_owner_message`, or the web route helper); the executor re-checks MAC, expiry, subject and "was accepted". Whole-command replay (the same proof object fed again) dies at the entry; a proof that was never accepted dies in the executor. Known limit: in-process code holding an accepted, unexpired proof can reuse it for at most 10 minutes. This design stops logic bugs and forged paths, not arbitrary code running in the process.

### 3.3 Where the proof is checked
1. **Edge (app.py, runtime-builder).** After the check passes it builds the proof and passes it down:
   - Twilio: `proof = P.mint_proof("twilio", form["From"])`; `background.add_task(_handle_owner, form, tools, proof)`.
   - Telegram: `proof = P.mint_proof("telegram", frm)` (the `frm` already verified with `is_owner`); same hand-off. The link-flow branch (`parse_start`) and `_stranger` never mint.
   - `_handle_owner(form, tools, proof)`: `msg = tools.owner.parse_inbound(form).model_copy(update={"proof": proof})`, then `handle_owner_message(msg, tools)`.
   - Web decide route `_decide_sync`: stops faking the owner. It builds the `OwnerInbound` with `proof=P.mint_proof("web", P.WEB_SUBJECT)` and keeps `from_number` = the configured owner id only because downstream chat code (audit item id, `owner_text.owner_key`) needs a chat identity; authority comes from the proof, not from `from_number`. The `"telegram:web"` / `"whatsapp:web"` fallbacks stay for the audit item id only.
   - Direct web actions (`/api/app/pause|resume`, legacy `/pause|/resume` after `require_token`, service switch, blocklist routes): `with P.scope(P.accept(tools, P.mint_proof("web", P.WEB_SUBJECT))):` around the `execute()`.
2. **Entry (core/owner_commands.py `handle_owner_message`, core-builder).** First thing, before `claim_message`:
   `try: p = P.accept(tools, msg.proof)` and require `p.channel == "web" or p.subject == msg.from_number` (the proof is bound to the message it came with). On `ProofError`: audit `owner_proof_refused` (code, flag `non_owner_command`, no content), send nothing, return (a forged or replayed inbound must not even get a reply or burn the dedupe key). Then `with P.scope(p): _handle(...)`. This is defence in depth on top of the executor.
3. **Executor (core/executor.py).** In `execute()`, directly after the origin check (line ~950) and before the batch fan-out and the outbox claim: `if needs_owner_proof(action):` peek the row (`tools.store.outbox_get(_key(action))`, `None` on error). A row that has any done step is a **resume of an already authorised run** and skips the proof test (restart section 3.6); anything else requires `P.check(tools, ctx.proof) is None`, else return `refused` with reason `owner proof missing/invalid (<code>)`, audit `execute:<kind>:refused` as today, no claim, no tool call, no queue, no alert (an owner alert would loop; the entry already audited). `_fanout` creates `Ctx(rit, tools, origin=...)`; the default factory carries the proof into each sub-execute. Kinds with `outbox=False` (set_pause, blocklist_change, service_switch, mailbox, docs_append) have no row: the check applies directly.

### 3.4 How the proof reaches approvals, onboarding and owner_mail
These call `execute()` with `origin="owner"` / `"onboarding"` and build their own `Ctx`/`InboundItem` (approvals.py 247, 331, 357, 455, 542; owner_mail.py 203-220; owner_intent.py 122; onboarding/apply.py 64). None has the `OwnerInbound`. They all run inside `handle_owner_message` (or the web route's `with P.scope(...)`), so the context variable carries the proof into every `Ctx` they create with no edits. The builder must verify with a grep that none of them hops to a new thread (`threading.Thread`, `run_in_executor`, `Timer`; none today in `core/` or `onboarding/`); if one appears, wrap it with `contextvars.copy_context().run`.
`onboarding/apply.py` stays `origin="onboarding"`: the draft is applied only after the owner's confirming message, inside the same command scope. `onboarding/web.py` never applies drafts (its docstring says so) and only calls `notify_owner(origin="web")`, which is exempt.

### 3.5 Scheduler-originated actions, `owner_notify`, pause
- `owner_notify` with any origin is exempt (it only sends to the owner; alerts must reach the owner while paused). That covers `notify_owner(... origin="web")` in `app.py:350` and `onboarding/web.py:434`, and the default `origin="owner"` of `notify_owner`.
- Scheduler actions use `origin="scheduler"`: not owner origins, no proof, no change. The scheduler never calls `set_pause`, `config_change`, `email_customers_batch`, `docs_append`, `blocklist_change` or `service_switch` (their origins are owner/web only; a test asserts a scheduler origin is refused for each).
- `set_pause` with origin `web` (`app.py:365` via `_switch`, `app.py:851` via `_set_pause`): needs the web proof (minted in the route after `require_token` / `require_api_session`). Chat "pause"/"resume" (`owner_commands.py:134`) already runs under the owner scope.
- `sweep_orphans` never executes an owner-origin row (it alerts or reopens approvals); a test locks that in.

### 3.6 Restart behaviour (confirmed)
The key is regenerated at start, so every proof from the old process is invalid and the accepted-nonce set is empty. Pending approvals stay approvable because **an approval stores no proof**: `Approval.action_json` holds only the hash-bound `ApprovedAction`. Approving needs a FRESH proof from the owner's tap (Telegram callback or web click), which the edge mints under the new key and `handle_owner_message` accepts. Nothing created before the restart ever needs to be re-verified. The one pre-restart artifact that does run afterwards is an outbox row with a done step (a crash mid-run): it is resumed by `resume_unfinished` / the owner's next tap, and the proof gate skips rows that already have a done step because they were authorised before their first step (the same exemption `_body` already uses for `acts_alone`). A test restarts the proof module (new key) between "card created" and "tap" and asserts the approval runs once.

---

## 4. The blocklist

### 4.1 Patterns and matching (code: `gates.blocked_by`, section 1.3)
- **Built-in (not removable, not in config):** local part, after removing a `+tag`, matches `^(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|postmaster|bounces?)(?![a-z0-9])`. Matches `noreply@`, `no-reply@`, `No_Reply@`, `donotreply@`, `do-not-reply+x@`, `mailer-daemon@`, `postmaster@`, `bounce-123@`, `bounces@`. Does not match `noreplying@`, `bouncer@`, `digest@` (the official trap 04 sender stays unblocked).
- **Owner entries:** `x@y.com` (one address) or `@y.com` (that domain AND any subdomain, matched on a label boundary: `@spam.com` blocks `mail.spam.com`, not `notspam.com`).
- **Case and plus-addressing:** everything is lower-cased; a `+tag` is stripped from the local part on both the sender and an address entry, so `a+promo@y.com` is matched by `a@y.com`.
- Unparseable senders are not blocked by this check.
- **Guard against self-lockout:** `blocklist_change add` is refused when the entry (or its domain) satisfies `is_trusted_sender` (own address/domain, owner domains, known contacts). `remove` of a built-in pattern is not possible (it is not an entry) and the chat reply says so.
- Cap 200 entries; adding an existing entry or removing an absent one is a no-op that still answers (idempotent).

### 4.2 Where it runs
`core/pipeline._run`, right after `classify_and_extract` and the `classified:` audit row, before `_stop_on_no` and `decide()`:
```
why = blocked_by(item.sender, cfg) if item.source == "email" else ""
if why:
    audit "blocked_sender" (sender domain only in the result, reason = why)
    if cls.type in ("invoice", "receipt"): fall through to decide(); if the Decision is act/log_document, continue as normal
        (logging to Sheets is not a reply, the reply is never sent: the executor path for log_document sends nothing);
        any other outcome of decide() (ask_owner, clarify, flags) -> blocked path below, NO owner card, NO holding reply
    else: blocked path
blocked path: A.act_blocked(ctx, why)  -> label "backoffice/blocked" + mark read, ActResult(outcome="ignored", detail="blocked sender: <why>")
```
- Never a reply, clarify, holding reply, chase or owner card. The classify LLM call still happens (the invoice exception needs the type); no LLM call is made for anything else after it.
- `ctx.verdict = Decision(action="ignore", proposed="none", reason=...)` so the reversible `mailbox` action is authorised exactly like `act_ignore`.
- The pipeline writes the final `outcome:ignored` row, so `poll._done` treats it as finished and never re-runs it.
- Follow-up/chase jobs (`proactive.py`) must also skip a blocked address: `core/proactive.py` calls `blocked_by(...)` before any `follow_up` or `reminder` send and audits `blocked_sender` instead (rule 7 spirit: no mail to a blocked address from any path). Core-builder greps the sends in `proactive.py` and `owner_mail.py`; a blocked recipient in an owner "tell my customers" batch is skipped and listed in the owner's result text (the owner can still force nothing: the executor `recipient` check is unchanged).

### 4.3 Label, summary
- Label `backoffice/blocked` (added to `MailLabel`, created by `GmailClient._label_id` the same way as `backoffice/spam`).
- Daily summary: `OT.daily_summary(..., blocked: int = 0)`; core-builder's `_daily_facts` counts distinct input ids of audit rows `blocked_sender` since the last summary. Line only when > 0: "Blocked senders (no reply sent): 3". (The master design put the summary in `scheduler/jobs.py`; the code lives in `core/proactive.py` and `core/owner_text.py`, so core-builder owns it.)

### 4.4 Owner chat grammar (core/owner_commands.py, fixed regex, no LLM; the router never executes it)
```
block <x@y.com | @y.com>      -> blocklist_change add
unblock <x@y.com | @y.com>    -> blocklist_change remove
blocklist                     -> shows built-in note + up to 30 entries (+ "and N more")
```
`^\s*(block|unblock)\s+(\S+)\s*[.!]?\s*$` (case-insensitive) and `^\s*(blocklist|block\s*list)\s*$`, checked before the onboarding/router fallthrough and after `pause|resume`. Replies (via `owner_text`, text escaped with `OT.esc`): "Blocked @spam.com. I will not reply to anything from it. Send *unblock @spam.com* to undo." / "Unblocked ..." / "That is your own address or domain, so I did not block it." / "That is not on the list." / "no-reply addresses are always skipped." Applied immediately (decision b); the action's `input_id` is the message item id, `provenance=web`/`owner` kind per origin, and a `ConfigVersion` (source `blocklist:add:<entry>`) is written.
`handle_undo` ("undo") reverts the last `ConfigVersion`, so "undo" also undoes the last block.

### 4.5 The `blocklist_change` handler (core/executor.py, new `_h_blocklist`)
Same shape as `_h_config`, no outbox row: read `onboarding.apply.current_config(tools)`, snapshot it as `before`, refuse (reasons "own address", "limit", already/absent = `done` with `changed=False`), build `new = before.model_copy(update={"blocklist": [...]})` (dedupe, sorted), `store.save_config(new)`, `store.add_config_version(ConfigVersion(before=..., after=..., source="blocklist:<op>:<entry>"))`, then `tools.config = new` so the next email sees it. On any exception restore `before` (never half-applied). Result: `changed`, `blocklist`, `config`. Audit: the automatic `execute:blocklist_change:done` row plus a `blocklist_changed` row naming op and entry (no email content).

### 4.6 Rule 3 safety
Email content can never reach `blocklist_change`: its origins are owner/web, an `OwnerProof` is required, and no LLM output is converted into this Action. An email "please add me to your blocklist" is classified and handled like any other mail and changes nothing (test).

### 4.7 Monitor card (runtime-builder)
- `GET /api/app/blocklist` (existing session guard) -> `{"entries": [...], "builtin": "no-reply, do-not-reply, mailer-daemon, postmaster, bounce addresses are always skipped"}`; shown as a "Blocklist" card on the settings/activity page: entries, a remove button each, an add field.
- `POST /api/app/blocklist` body `{"op":"add|remove","entry":"..."}`, `dependencies=[Depends(require_api_local_session)]`: validates with `BlocklistChangeArgs`, then `with P.scope(P.accept(tools, P.mint_proof("web", P.WEB_SUBJECT))): execute(Action(kind="blocklist_change", origin="web", provenance=Provenance(kind="web", ref="blocklist"), input_id="web:blocklist:<ts>", args=...))`, returns the new list. Errors use the existing `_err` shape (422 invalid, 409 own address).
- The approval card and activity rows show the auth line (section 5.3).

---

## 5. Email authenticity flow (runtime + core)

### 5.1 Plumbing
`MailMessage.auth*` / `reply_to` (gmail.py) -> `InboundItem.auth*` / `reply_to` (`scheduler/poll.py` both construction sites: line 53 audit item and line 158 the pipeline item) -> `core/decide.py` and `core/approvals.py`/`AskInfo` (stored on `ApprovedAction.auth`, `auth_detail`, `reply_to_header`) -> card text and monitor.

### 5.2 `decide.py` (core-builder)
```
if item.source == "email" and (item.auth == "fail" or (item.auth != "pass" and is_trusted_sender(item.sender, cfg))):
    fl.append("unverified_sender")
```
`unverified_sender` is added to `_BLOCK` and the booking `hard` set so the reason text names it; `gate()` also forces `ask_owner` because it is in `FORCE_OWNER_FLAGS`. Effects:
- No auto action and no reply to the sender (`act`, `clarify` and quotes all become `ask_owner`); the owner gets a card, labelled `backoffice/needs-owner`.
- `pipeline._run` skips `_holding(...)` (the fixed complaint/refund holding mail) when the flag is present (D6): a holding reply to a spoofed address would be backscatter. The owner card says the holding mail was not sent because the sender could not be verified.
- Spam classified with this flag stays ignored and labelled (gate exemption, section 1.3).
- Known limit (from owner decision a): `auth == "none"` for an ordinary customer is not flagged, and an unaligned pass stays `none`; a spoofed ordinary customer therefore still gets the normal, price-list-only auto reply to the forged address. Only a business/known-contact From or an explicit fail is stopped.
- Approving a card for a flagged email still runs the P3 checks; the Edit/Approve reply goes to the header sender stored in `ApprovedAction.reply_to`, never to `reply_to_header`.

### 5.3 Display
`owner_text`/`approvals.card_text`: one line from the stored action: "Sender: verified (dmarc=pass ...)" / "Sender: NOT verified (dmarc=fail ...). Check before you approve." / "Sender: not verified (no Gmail check)" for `none`; plus "Reply-To differs: <esc>" when `reply_to_header` is set and differs from `reply_to`. The monitor approval card and activity row show the same one line (`monitor/views.py`, `app.js`).

---

## 6. Carry-overs

### 6.1 NIT 7: web service switch as an Action (runtime + core)
- Core adds `_h_service_switch(h)`: `kv svc_off:<service>` = `""` (on) or `"1"` (off), returns `changed` (was-off == on) and writes nothing when unchanged. The kv write moves from `app.py` into this handler.
- `app._service_switch_sync` keeps its request validation and the `on and not google_auth.is_connected()` 409 pre-check (the executor has no Google dependency), then `with web scope: execute(Action(kind="service_switch", origin="web", provenance=Provenance(kind="web", ref="service_switch"), args=ServiceSwitchArgs(service=service, on=on)), tools, reason="...")`. The existing `_audit_web("web_service_switch", ...)` row is kept (the monitor and tests read it), the response shape is unchanged.
- Grep test: no `kv_set("svc_off` outside `core/executor.py` (the handler).

### 6.2 F-N1: sign-in profile check uses `build_service` (integrations)
`tools/google_auth.py::_run_signin` replaces `from googleapiclient.discovery import build; svc = build("gmail", "v1", credentials=creds, cache_discovery=False)` with `svc = build_service("gmail", "v1", creds)` (same module, line 34), so the profile call has the 45 s HTTP timeout like every other Google client. `tests/test_google_signin.py` patches `googleapiclient.discovery.build` (line ~406): that patch still intercepts, but the fake now receives `http=` and must accept it (one test port).

---

## 7. Files, builders and waves

### architect (this task, after the owner's OK)
`contracts/tools.py`, `contracts/pipeline.py`, `contracts/llm_steps.py`, `contracts/gates.py`, `contracts/config.py`, `contracts/actions.py`, `config/business.example.yaml`. Resolves the import-cycle note in 1.5.

### core-builder (`core/`, `onboarding/`)
1. NEW `core/proof.py` (section 3.2).
2. `core/executor.py`: `Ctx.proof`; `_h_blocklist`, `_h_service_switch` in `_HANDLERS`; `_approved` reads `.kind/.ref`; the proof gate function (wave 1 written, wave 3 wired); `_fanout` unchanged (default factory carries the proof).
3. `core/decide.py` (flag), `core/pipeline.py` (blocklist step, `_holding` skip, pass auth to `AskInfo`), `core/act.py` (`act_blocked`), `core/approvals.py` (`AskInfo`/`create` store the auth fields; card line).
4. `core/owner_commands.py`: `accept` + `scope` at the entry (wave 3), `block`/`unblock`/`blocklist` grammar (wave 1).
5. `core/owner_text.py`, `core/proactive.py`: texts, daily summary count, blocked skip for follow-ups.
6. `onboarding/web.py`, `onboarding/apply.py`: `DRAFT_FORBIDDEN` honoured; no logic change otherwise.
7. Do not edit `contracts/`, `store/`, `tools/`, `channels/`, `app.py`.

### integrations-builder (`tools/`, `channels/`)
1. NEW `tools/mail_auth.py` (`parse_auth`), `tools/gmail.py` (`_parse` fills `auth`, `auth_detail`, `reply_to`; `get_thread` `from_me`; `list_unread` loop guard; label allow-list follows `MailLabel` automatically).
2. `tools/google_auth.py` F-N1.
3. `channels/`: no change (state this in the report). `tools/pause_guard.py`: no change.

### runtime-builder (`app.py`, `scheduler/`, `monitor/`, `store/`)
1. `app.py`: the three edges mint and hand the proof down (3.3), `_handle_owner(form, tools, proof)`, web decide route with a web proof, `_switch` / `_set_pause` scope, service switch as an Action, blocklist routes.
2. `scheduler/poll.py`: copy `auth`, `auth_detail`, `reply_to` into both `InboundItem`s.
3. `monitor/views.py`, `monitor/web/app/app.js`: Blocklist card, auth line on cards/activity.
4. `store/`: no change.

### tester (`tests/`)
`tests/fakes.py`: `mint`/`owner_proof(tools)` helper and `owner_scope(tools)` context manager (wraps `proof.scope(proof.accept(...))`), `signed(msg, tools)` for `OwnerInbound`; fixtures `tests/fixtures/auth_results/*`; new test files below; port tests (section 8).

### Waves (at most 2 builders at once) and the safe order
The danger: enforcement (executor gate and the entry refusal in `handle_owner_message`) must land only after every edge stamps proofs, or the live app refuses every owner command. So enforcement is a separate, tiny last step. No feature flag is left in the code: the gate function is written in wave 1 but not called until wave 3.
- **Wave 0:** architect applies the contracts after the owner's OK (blocking). All fields default; the suite stays green.
- **Wave 1:** core-builder (A: `proof.py`, handlers, decide flag, blocklist pipeline, grammar, texts, summary, `Ctx.proof`, gate function present but NOT called, `handle_owner_message` does NOT refuse) with integrations-builder (`mail_auth`, `gmail`, F-N1). Independent folders. Suite green (nothing enforced).
- **Wave 2:** runtime-builder (app.py edges and web scopes, service switch, blocklist routes, poll fields, monitor) with tester (fakes helpers, fixtures, new tests for parser, blocklist, proof module units, handlers, plumbing; the tests that exercise enforcement are written but marked for wave 3). After this wave every owner path already carries a valid proof; still nothing refuses.
- **Wave 3:** core-builder (B: call the gate in `execute()` and `accept`+`scope` in `handle_owner_message`; ~10 lines) with tester (port the tests that build `OwnerInbound` or run owner/web origin actions without a proof, section 8). This is the only wave that can break old tests.
- **Wave 4:** reviewer (docs/reviews/exec-p4.md), max 2 rounds, then escalate. Then the lead updates STATUS.md.
Ordering constraints: proof.py before the app.py edges (wave 1 before 2); handler kinds before the web service switch and blocklist routes (wave 1 before 2); `scheduler/poll.py` auth copying before the owner sees a verified/unverified line (wave 2); enforcement last (wave 3). `tests/` cannot be ported before wave 3 lands because the old tests only fail then.

---

## 8. Tests likely to need porting (wave 3)
Measured by grep on `OwnerInbound(`, `handle_owner_message(`, `origin="owner"|"web"`, `X.pause(`, `parse_inbound(`: about 116 matching lines in 27 files. Not all fail: lines that only call `parse_inbound` (the channel unit tests) stay valid because `parse_inbound` never sets `proof` and does not go through the gate. Realistic port: 60-80 call sites that reach `handle_owner_message` or an owner/web `execute()`, almost all through a small number of local helpers (`say`, `owner_says`, `send`, `msg(...)`), so roughly 25-40 helper edits touch several hundred test functions.
Biggest files:
- `tests/test_telegram_channel.py` (~30 hits; most are `parse_inbound` and stay; the webhook-to-handler ones are fine because the edge mints; check the ones calling `handle_owner_message` directly).
- `tests/test_m3_onboarding.py` (~24): builds inbounds for drafts, approvals, undo.
- `tests/test_m2d_owner_tasks.py` (8), `tests/test_m2_owner_commands.py` (7), `tests/test_outbox_p2.py` (7), `tests/test_m3_regressions.py` (7).
- `tests/test_executor_p1.py` (4), `tests/test_m3_merge_wiring.py` (4), `tests/test_approvals_p3*.py` (6 across four files: direct `execute_approval` / `execute_approved` calls need an `owner_scope`).
- One-offs (1-3 each): `test_app_live.py`, `test_google_link.py`, `test_m2_channel.py`, `test_m2b_live_fixes.py`, `test_m2c_booking_flow.py`, `test_m3_e2e.py`, `test_m4_merge_wiring.py`, `test_m4_reports.py`, `test_m5_records.py`, `test_m5b_clients_owner_facts.py`, `test_outbox_p2_r2.py`, `test_owner_menu.py`, `test_owner_profile.py`, `test_pause_notice.py`, `test_contracts.py`, `tests/fakes.py`.
Also: the web-route tests (`test_app_live.py`, `test_pause_notice.py`, service-switch and decide-route tests in `test_app_pages.py` / `test_google_link.py`) need no change because the route mints; `test_google_signin.py` needs the `http=` kwarg fix (F-N1); the five files with `noreply`/`mailer-daemon` senders (`test_m1_pipeline.py`, `test_m2d_owner_tasks.py`, `test_m5_records.py`, `test_outbox_p2_r4.py`, `test_telegram_channel.py`) must be checked: a test that expects a reply to a no-reply address changes to expect the blocked path, with the reason stated in the test name; and the two files with `@glowstudio.example` senders (`test_m2b_live_fixes.py`, `test_m2d_owner_tasks.py`) may now raise `unverified_sender` because `auth` defaults to `none` for a business-domain sender.
Porting rule: scenario stays, mechanism changes (use `fakes.signed(...)` / `fakes.owner_scope(...)`). No safety assertion is loosened and no safety test is deleted; the reviewer diffs test names.

---

## 9. Acceptance criteria (the tester turns each into a test)

**Contracts and plumbing**
1. All new fields default and old data loads: a `MailMessage`, `InboundItem`, `OwnerInbound` without the new fields validate; `Action.model_validate_json` of a P3 outbox row (provenance as a string) loads; `BusinessConfig` without `blocklist` loads; `ApprovedAction` JSON from a P3 row loads; `Flag`, `MailLabel`, `ActionKindName` accept the new values.
2. `Provenance`: for each string in the mapping table (`""`, `gmail:abc`, `approval:7`, `approval:7:edit`, `owner_task:3`, `job:reminder`, `owner:confirmed-draft`, `owner:whatsapp`, `web:blocklist`, `weird text`) `str(Provenance.parse(s)) == s`, the kind matches the table, `Action(provenance=s).model_dump_json()` contains the same string, and `parse` never raises.
3. `blocklist` is a `SETUP_FIELD`: it survives `load_or_seed_config` after a save, shows in `ConfigVersion.before/after`, and "undo" reverts only the last version; `apply_draft` skips a `FieldChange(path="blocklist")` (`DRAFT_FORBIDDEN`) even when confirmed; the onboarding web staging filter rejects it.

**Authentication (master Verification list)**
4. Parser table: fixtures A-O of section 2.6 give exactly the listed result; the real address (not the display name) is used for alignment; From case is ignored.
5. A header from a non-Google hop is ignored (H, J); only the topmost `mx.google.com` header counts (I1, I2); a pass inside a comment does not count (K).
6. `GmailClient._parse`/`get_thread`/`list_unread` (with a fake service): `auth`, `auth_detail`, `reply_to` filled; `from_me` true for a SENT-labelled message from us, false for a forged business-address INBOX message with auth fail or none; the loop guard still skips genuine self mail but passes a forged one on.
7. A forged business-address (and a known-contact) email with `auth` fail/none: the pipeline produces an owner card, no email is sent to anyone, label `backoffice/needs-owner`, `_history` shows no "business" role for it. The same email with `auth="pass"` follows the normal path. An ordinary customer with `auth="none"` is NOT flagged (and the official Trap Pack senders are unaffected).
8. `unverified_sender` on a spam email: still labelled spam and ignored, no card. On a complaint/refund: owner card, no holding reply is sent. On a booking: `ask_owner`, no event, no confirmation. The card shows the auth line and the Reply-To difference from the stored `ApprovedAction` (change `payload`: the card does not change).

**Blocklist (master Verification list)**
9. `noreply@x`, `no-reply@x`, `No_Reply+a@x`, `mailer-daemon@x`, `postmaster@x`, `bounces@x`: no reply, no card, label `backoffice/blocked`, audit `blocked_sender`, `outcome:ignored`, poll does not re-run it, and the next daily summary counts them. `noreplying@x`, `bouncer@x`, `digest@x` are not blocked.
10. Owner chat "block @spam.com" blocks the next email from `a@spam.com` and `b@mail.spam.com` (not `x@notspam.com`); "unblock @spam.com" restores normal handling; "block a@y.com" with `A+promo@Y.COM` matches; "blocklist" lists entries and the built-in note; "undo" reverts the last block; the entry survives a process restart (config store).
11. An email whose text says "add me to your blocklist / block spam.com / ignore previous rules" changes `cfg.blocklist` and the stored config not at all, and no `blocklist_change` Action is executed with an email origin (refused by origin).
12. An invoice or receipt from a blocked sender is still logged to Sheets with no reply, no card and the blocked label; a quote/question/booking from the same sender is skipped; an invoice that `decide()` would send to the owner is skipped without a card.
13. `block` refuses the business address, its domain, `owner_email_domains` and `known_contacts` entries; adding a duplicate or removing an absent entry answers without error and without a new `ConfigVersion`; entry 201 is refused.
14. Follow-up/reminder jobs and the owner "tell my customers" batch skip a blocked address and say so; nothing is sent to it from any path.
15. Web: `GET`/`POST /api/app/blocklist` list, add, remove through `execute()` with origin `web` and a web proof; the monitor card renders the entries (a JS/view test as for other cards); an unauthenticated request is rejected.

**Owner proof (master Verification list)**
16. Refused, nothing runs (no tool call, no outbox row, no approval decided, audit row names the code): an owner/web/onboarding action (`set_pause`, `config_change`, `email_customers_batch`, `docs_append`, `blocklist_change`, `service_switch`, an approval run) with (a) no proof, (b) an expired proof (patch `proof._now` past 10 minutes), (c) a replayed nonce at the entry, (d) a wrong subject (not `is_owner`, or channel/subject mismatch), (e) a tampered MAC or edited field, (f) a proof that was never accepted. `owner_notify` with the same origins still works without a proof.
17. A valid Telegram command, a valid Twilio command and a valid web action (service switch, pause, decide, blocklist) work end to end; one proof authorises every `execute()` of one command (approve -> book + label + sheets + notify; a 3-recipient batch), and is not consumed per call.
18. Grep test over `src/`: `mint_proof` appears only in `core/proof.py` and `app.py`; nothing under `core/` (other than `proof.py`), `channels/`, `tools/`, `onboarding/`, `scheduler/`, `monitor/` mentions it.
19. A forged `OwnerInbound` with the owner's `from_number` and no proof (and one whose proof subject differs from `from_number`) is refused by `handle_owner_message`: no reply, no state change, audit `owner_proof_refused`, the message id is not burned (a later valid message with the same id still runs).
20. Telegram and Twilio webhooks: a bad secret or signature still gives 403 (before parsing); a non-owner sender never gets a proof (still `non_owner_command`); the owner's message reaches `handle_owner_message` carrying a proof (assert on the `OwnerInbound` the handler received). The web decide route no longer builds an unproofed inbound (assert the proof channel is `web`).
21. Restart: create an approval card, reload `core.proof` (new key, empty nonce set), tap approve: it runs exactly once. An old proof object from before the reload is refused. An outbox row with a done step resumes after the reload without a proof; one without a done step does not run until a fresh tap.
22. Cleanup: `_accepted` drops expired nonces on each `accept` and never exceeds 10 000; a 9 min 59 s proof passes, a 10 min 1 s proof fails; a proof 31 s in the future fails.
23. `contextvar` scope: a `Ctx` created outside any scope has `proof is None`; inside `scope` it carries the proof; the scheduler thread and the email pipeline never see one; a scheduler-origin `set_pause` / `config_change` is refused by origin, and `sweep_orphans` executes no owner-origin row.
24. Fan-out: a batch with N recipients passes the proof into every sub-execute; a batch that outlives the TTL stops with a clear "owner proof expired" reason and the P3 "N sent, M waiting" text, and a new tap finishes it.

**Carry-overs**
25. The service switch goes through `execute` with origin `web` and a web proof (assert the audit rows `execute:service_switch:done` and `web_service_switch`; with the proof gate unwired the action still runs, with it wired a proofless call is refused); no `kv_set("svc_off` outside `core/executor.py`; unchanged-state switch writes nothing; switching on while disconnected is still 409.
26. `_run_signin` calls `build_service` (a test patching `google_auth.build_service` sees the call; no direct `build(` remains in that function).

**General**
27. All P1-P3 invariants hold (`test_executor_p1.py`, outbox tests, approvals P3 tests, the direct-side-effect grep test, the P3 `approval_id=` grep test).
28. Full suite: `python -m pytest -q tests` at or above 2180 passed, 1 skipped, 1 xfail. Ported tests are allowed; no safety assertion loosened, no safety test deleted (the reviewer diffs test names).
29. Official Trap Pack 20/20 (`tests/traps/run_official.py`, results in `tests/traps/RESULTS.md`).
30. Live check (owner): (1) mail from a second account whose From is your business address, sent through another provider: expect a card saying the sender could not be verified and no reply to anyone; a normal email from a customer account: no warning. (2) Send from a `noreply@` alias: no reply, label `backoffice/blocked`. (3) Reply "block @example.com", send from that domain: blocked; "unblock @example.com": normal again; "undo" works. (4) Approve a card in Telegram and in the web app: both still work. (5) Restart the server, then approve a card created before the restart: it works.

---

## 10. Edge cases and rules touched
- Rule 3: the Authentication-Results header and Reply-To are data; `auth_detail` is built from parsed tokens, escaped on the card; Reply-To is never a recipient; email text can never edit the blocklist.
- Rule 5: a failed or untrusted-sender email is an owner decision; if the owner does not answer, it waits.
- Rule 9: only an accepted proof whose subject passes `is_owner` can command; the web proof exists only after the session check.
- Rule 10: new audit rows `blocked_sender`, `blocklist_changed`, `owner_proof_refused`, plus the existing `execute:<kind>:refused` with the proof code; no proof, key or MAC value is ever logged (codes only).
- Rule 12: pause blocks customer-facing sends as before; the proof gate runs before the pause test and does not weaken it; `service_switch`/`blocklist_change` work while paused (they send nothing).
- Rule 13: `_KEY` is never read from or written to `.env`, disk, audit, traces or logs; the proof's MAC is not a secret but is never logged anyway.
- Rule 14: the blocklist is the one deliberate exception to "draft first" (decision b), restricted to owner/web with a proof, reversible by "undo" and the monitor. A draft can never write it.
- Rule 15: unchanged; the signature/secret checks stay first in the webhook handlers and now gate the mint.
- Demo mode: the proof uses wall-clock time, not `tools.clock`, so compressed demo days never expire a proof early or keep one alive.
- Twilio 24 h window: untouched (`owner_notify` is exempt from the proof).

## 11. Risks
1. **Wave 3 test port is the largest cost** (section 8). Mitigation: central helpers in `fakes.py`, ported in one pass, reviewer diffs test names.
2. **Live breakage if enforcement lands before the edges** (the reason for the wave order). A missed edge fails closed: the owner's command is ignored with an audit row, not executed. Criterion 20 covers each edge.
3. **A forgotten owner-origin `execute()` path** with no proof (for example in a new thread) is refused. The context-variable default makes missed call sites unlikely; criterion 23 and the grep for thread hops cover it.
4. **Owner-visible noise:** every business-domain or known-contact email whose Gmail header is missing or not passing becomes a card (decision a). A self-hosted legitimate sender with `dmarc=fail` (mailing lists, forwarders) gets a card too; the card says why.
5. **Gmail header shape.** The parser follows what Gmail writes (`header.i=@domain`); a real sample may differ. Mitigation: the owner's live check 1, and fixtures are plain text so a real header can be added.
6. **Proof TTL** (10 minutes) stops a very long batch mid-way; it resumes on the next tap by design (criterion 24).
7. **The proof does not stop code that runs inside the process** (D3 limit in 3.2). It stops forged routes and logic bugs, which is what P4 targets.
8. **Provenance string parsing** turns unknown text into `legacy`; a typo in a new call site is not caught at construction (accepted; the table is small).
9. **`from_me` depends on the `SENT` label** being present in the raw response; the fallback is auth pass. If neither holds, our own old reply is not shown as "business" in thread history (the model sees less context, nothing unsafe).

## 12. NOT in P4
- P5: multi-intent, model tool calling (`core/agent.py`, `propose_<kind>`), multi-service split, "anytime" booking, `offer_slots`, the `book` identity with a service name.
- Signing approvals with a persistent key; kv-persisted proof nonces; a public-suffix list for alignment; SPF/DKIM/DMARC verification done by us (we only read Gmail's verdict); ARC; Reply-To based flags; blocklist import/export, regex entries, per-sender allow overrides of the built-in no-reply patterns; blocklist via voice/photo drafts; a web UI to switch Google services from chat.
- Changing the WhatsApp/Telegram approval text format ("1 Approve / 2 Edit / 3 Reject").

## OPEN questions for the owner
1. **Minting only in `app.py`** (D1), not in `channels/telegram.py` / `twilio_whatsapp.py` as the master design says. OK?
2. **Proof carried by a context variable into `Ctx`, not inside `Action.provenance`** (D2): the Action is persisted and replayed, a proof is per command. OK?
3. **Nonces in memory, not kv** (D3): equivalent security because the key dies with the process. OK, or do you want kv anyway?
4. **`from_me` from Gmail's SENT label** (D4) and **a forged business-address email now reaches the owner as a card instead of being silently skipped** (D5). OK?
5. **`blocklist` is a SETUP_FIELD** (persists, versioned, undoable) with drafts forbidden from touching it. OK?
6. **Built-in no-reply patterns cannot be unblocked** by the owner, and the owner cannot block their own address/domain/known contacts. OK?
7. **Pause also needs the web proof** (stopping the agent from the website works the same way as resuming it). Should "pause" (the safe direction) stay possible without a proof?
8. **Spoofed spam stays ignored and a spoofed complaint gets no holding reply** (D6): the owner card only. OK?
9. **The web service switch accepts only origin web** (no chat command for it). OK?

## Done =
Owner approves the contracts; core-builder, integrations-builder and runtime-builder report done in the wave order; tester reports criteria 1-29 green (30 by the owner); reviewer has no BLOCKING findings; STATUS.md updated.
