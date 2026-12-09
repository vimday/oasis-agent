"""Review package: one self-describing artifact a second reader can recompute.

A package binds what a research result rests on, so a reviewer re-derives it from the
package's own bytes instead of trusting a summary:

- `plan`: the plan document and its digest, whatever experiment wrote it;
- `input_manifest` and `input_manifest_sha256`: the typed three-layer manifest
  (`input_manifest`) and the digest of its canonical JSON;
- `code`, `config`, `data`, `results`: the code identity (one digest per repo-relative
  module path), the configuration, the dataset and the results, each as a canonical JSON
  document with its digest;
- `verification`: what was checked, by which verifier, with which verdict and reasons;
- `close`: whether the package is closed, and how a reviewer recomputes it.

`independence` is fixed at `second_implementation_same_repo` and `independent_time_proof`
at `not_established`: a second reader inside this repository is not an independent
implementation, and nothing here proves that any plan or dataset existed before the
window it describes. `execution_eligible` is the literal `false`.

`verify_review_package` re-derives every digest from the package contents and returns the
fixed reasons it could not confirm; an empty list means the package is internally
consistent. With `raw_root` and `code_root` it also re-hashes the retained bytes and the
module files, which the package alone cannot prove.
"""

import json
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from ..models.common import canonical_json, sha256_hex
from .input_manifest import (
    InputManifestRefused,
    ResearchInputManifest,
    manifest_digest,
    validate_manifest,
)

Record = dict[str, Any]
REVIEW_PACKAGE_SCHEMA: Final[Literal["oasis.review-package.v1"]] = "oasis.review-package.v1"
VERIFICATION_SCHEMA: Final[str] = "oasis.review-package-verification.v1"
CODE_IDENTITY_SCHEMA: Final[Literal["oasis.code-identity.v1"]] = "oasis.code-identity.v1"
INDEPENDENCE: Final[Literal["second_implementation_same_repo"]] = "second_implementation_same_repo"
INDEPENDENT_TIME_PROOF: Final[Literal["not_established"]] = "not_established"
DOCUMENT_FILE_LIMIT: Final[int] = 1 << 22

type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type SchemaId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")]
type ShortText = Annotated[str, Field(min_length=1, max_length=256)]
type LongText = Annotated[str, Field(min_length=1, max_length=1024)]

# Refusals that keep their own category instead of the generic malformed one.
_CONTRACT = frozenset(
    {
        "document_not_canonical_json",
        "binding_digest_mismatch",
        "binding_schema_id_mismatch",
        "code_module_path_not_relative",
        "input_manifest_digest_mismatch",
        "code_identity_digest_mismatch",
        "verification_verdict_reasons_conflict",
        "close_status_recovery_conflict",
    }
)


class ReviewPackageRefused(Exception):
    """The package or one of its documents cannot be verified; `category` is fixed."""

    def __init__(self, category: str):
        super().__init__(f"review package refused: {category}")
        self.category = category


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


def _refusal(error: ValidationError) -> ReviewPackageRefused:
    """The fixed category of one model refusal; a contract error keeps its own name."""
    kinds = {e["type"] for e in error.errors()}
    contract = sorted(kinds & _CONTRACT)
    return ReviewPackageRefused(contract[0] if contract else "package_malformed")


def _document_problem(document: object) -> str | None:
    """Why this document is not canonical JSON evidence, or None.

    Integers, strings, booleans, null, arrays and objects only: a float cannot be an exact
    base-unit quantity and a tuple would serialize differently from what was retained.
    """
    if not isinstance(document, dict):
        return "document_not_object"
    stack: list[object] = [document]
    while stack:
        value = stack.pop()
        if isinstance(value, float):
            return "document_not_canonical_json"
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    return "document_not_canonical_json"
                stack.append(item)
        elif isinstance(value, list):
            stack.extend(value)
        elif not isinstance(value, (str, int, bool, type(None))):
            return "document_not_canonical_json"
    return None


def _relative_path_problem(path: str) -> str | None:
    if not path or path.startswith("/") or "\\" in path:
        return "code_module_path_not_relative"
    if any(part in ("", ".", "..") for part in PurePosixPath(path).parts):
        return "code_module_path_not_relative"
    return None


class Binding(_Strict):
    """One canonical JSON document with the digest a reviewer re-derives from it."""

    schema_id: SchemaId
    document: dict[str, object]
    sha256: Digest

    @model_validator(mode="after")
    def _contract(self) -> Self:
        if _document_problem(self.document) is not None:
            raise PydanticCustomError(
                "document_not_canonical_json",
                "a bound document must be canonical JSON with exact integers only",
            )
        if self.sha256 != sha256_hex(canonical_json(self.document)):
            raise PydanticCustomError(
                "binding_digest_mismatch", "the declared digest is not the document's digest"
            )
        declared = self.document.get("schema", self.document.get("schema_version"))
        if declared != self.schema_id:
            raise PydanticCustomError(
                "binding_schema_id_mismatch",
                "the declared schema id is not the document's own schema id",
            )
        return self


class CodeIdentity(_Strict):
    """The bytes of the modules that produced the result: one digest per module path."""

    schema_: Literal["oasis.code-identity.v1"] = Field(alias="schema")
    modules: Annotated[dict[str, Digest], Field(min_length=1)]

    @model_validator(mode="after")
    def _contract(self) -> Self:
        for name in self.modules:
            if _relative_path_problem(name) is not None:
                raise PydanticCustomError(
                    "code_module_path_not_relative",
                    "a module path must be relative to the code root",
                )
        return self


class VerificationRecord(_Strict):
    """What a verifier checked, and what it concluded; it never claims more independence."""

    scope: LongText
    verifier: ShortText
    checks: Annotated[list[ShortText], Field(min_length=1, max_length=64)]
    verdict: Literal["consistent", "refused"]
    reasons: Annotated[list[ShortText], Field(max_length=64)]
    independence: Literal["second_implementation_same_repo"]
    independent_time_proof: Literal["not_established"]

    @model_validator(mode="after")
    def _contract(self) -> Self:
        if (self.verdict == "consistent") == bool(self.reasons):
            raise PydanticCustomError(
                "verification_verdict_reasons_conflict",
                "a consistent verdict carries no reasons and a refusal carries at least one",
            )
        return self


class CloseSemantics(_Strict):
    """Whether the package is closed, and how a reviewer recomputes it."""

    status: Literal["closed", "open_prefix", "unresolved"]
    recovery: Literal["recompute_from_retained_bytes", "unresolved_no_recovery"]
    reason: LongText

    @model_validator(mode="after")
    def _contract(self) -> Self:
        if self.status == "closed" and self.recovery != "recompute_from_retained_bytes":
            raise PydanticCustomError(
                "close_status_recovery_conflict",
                "a closed package must be recomputable from its retained bytes",
            )
        return self


class ReviewPackage(_Strict):
    schema_: Literal["oasis.review-package.v1"] = Field(alias="schema")
    execution_eligible: Literal[False]
    independence: Literal["second_implementation_same_repo"]
    independent_time_proof: Literal["not_established"]
    plan: Binding
    input_manifest: ResearchInputManifest
    input_manifest_sha256: Digest
    code: CodeIdentity
    code_sha256: Digest
    config: Binding
    data: Binding
    results: Binding
    verification: VerificationRecord
    close: CloseSemantics

    @model_validator(mode="after")
    def _contract(self) -> Self:
        if self.input_manifest_sha256 != manifest_digest(self.input_manifest):
            raise PydanticCustomError(
                "input_manifest_digest_mismatch",
                "the declared input manifest digest is not the manifest's digest",
            )
        if self.code_sha256 != code_digest(self.code):
            raise PydanticCustomError(
                "code_identity_digest_mismatch",
                "the declared code digest is not the code identity's digest",
            )
        return self


def code_digest(code: CodeIdentity) -> str:
    """sha256 over the code identity's canonical JSON."""
    return sha256_hex(canonical_json(code.model_dump(mode="json", by_alias=True)))


def code_identity(modules: Mapping[str, bytes]) -> CodeIdentity:
    """Code identity over retained module bytes, keyed by repo-relative module path."""
    try:
        return CodeIdentity(
            schema=CODE_IDENTITY_SCHEMA,
            modules={name: sha256_hex(raw) for name, raw in modules.items()},
        )
    except ValidationError as error:
        raise _refusal(error) from None


def document_binding(document: Mapping[str, Any]) -> Binding:
    """The binding of one canonical JSON document, with the schema id it declares itself."""
    declared = document.get("schema", document.get("schema_version"))
    if not isinstance(declared, str):
        raise ReviewPackageRefused("document_schema_id_missing")
    try:
        return Binding(
            schema_id=declared,
            document=dict(document),
            sha256=sha256_hex(canonical_json(document)),
        )
    except ValidationError as error:
        raise _refusal(error) from None


def package_digest(document: Mapping[str, Any]) -> str:
    """sha256 over the package's canonical JSON without its own digest field."""
    return sha256_hex(canonical_json({k: v for k, v in document.items() if k != "package_sha256"}))


def build_review_package(
    *,
    plan: Binding,
    input_manifest: ResearchInputManifest,
    code: CodeIdentity,
    config: Binding,
    data: Binding,
    results: Binding,
    verification: VerificationRecord,
    close: CloseSemantics,
) -> Record:
    """Assemble one review package; every digest inside it is derived here, none is copied."""
    package = ReviewPackage(
        schema=REVIEW_PACKAGE_SCHEMA,
        execution_eligible=False,
        independence=INDEPENDENCE,
        independent_time_proof=INDEPENDENT_TIME_PROOF,
        plan=plan,
        input_manifest=input_manifest,
        input_manifest_sha256=manifest_digest(input_manifest),
        code=code,
        code_sha256=code_digest(code),
        config=config,
        data=data,
        results=results,
        verification=verification,
        close=close,
    )
    body = package.model_dump(mode="json", by_alias=True)
    return {**body, "package_sha256": sha256_hex(canonical_json(body))}


def validate_package(data: object) -> ReviewPackage:
    """One package from an untrusted projection; a fixed category names the refusal.

    The package's own `package_sha256` is derived over everything else, so it is not a
    field of the model: it is dropped here instead of being read as an unknown key.
    """
    body = data
    if isinstance(data, dict):
        body = {key: value for key, value in data.items() if key != "package_sha256"}
    try:
        return ReviewPackage.model_validate(body)
    except ValidationError as error:
        raise _refusal(error) from None


class _DuplicateKey(ValueError):
    pass


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        # The parser would keep the last value; a reader of the file may see the first.
        raise _DuplicateKey
    return out


def parse_document(raw: bytes) -> Record:
    """One strict JSON object from bytes; duplicate keys and non-objects refuse."""
    if len(raw) > DOCUMENT_FILE_LIMIT:
        raise ReviewPackageRefused("document_too_large")
    try:
        document = json.loads(raw, object_pairs_hook=_object)
    except _DuplicateKey:
        raise ReviewPackageRefused("document_duplicate_key") from None
    except RecursionError:
        raise ReviewPackageRefused("document_too_deep") from None
    except ValueError as error:  # JSONDecodeError and UnicodeDecodeError
        raise ReviewPackageRefused("document_not_json") from error
    if not isinstance(document, dict):
        raise ReviewPackageRefused("document_not_object")
    return document


def read_document(path: Path) -> Record:
    try:
        with path.open("rb") as handle:
            raw = handle.read(DOCUMENT_FILE_LIMIT + 1)
    except OSError as error:
        raise ReviewPackageRefused("document_unreadable") from error
    return parse_document(raw)


def _binding_reasons(name: str, value: object) -> list[str]:
    if not isinstance(value, dict):
        return [f"{name}_binding_malformed"]
    document, declared = value.get("document"), value.get("sha256")
    if not isinstance(document, dict) or not isinstance(declared, str):
        return [f"{name}_binding_malformed"]
    if _document_problem(document) is not None:
        return [f"{name}_document_not_canonical_json"]
    if declared != sha256_hex(canonical_json(document)):
        return [f"{name}_digest_mismatch"]
    schema_id = value.get("schema_id")
    if document.get("schema", document.get("schema_version")) != schema_id:
        return [f"{name}_schema_id_mismatch"]
    return []


def _raw_reasons(manifest: ResearchInputManifest, raw_root: Path) -> list[str]:
    reasons: list[str] = []
    for ref in manifest.raw_bytes:
        try:
            raw = (raw_root / ref.path).read_bytes()
        except OSError:
            reasons.append("raw_bytes_missing")
            continue
        if sha256_hex(raw) != ref.sha256:
            reasons.append("raw_bytes_digest_mismatch")
        elif len(raw) != ref.byte_length:
            reasons.append("raw_bytes_length_mismatch")
    return reasons


def _code_reasons(code: CodeIdentity, code_root: Path) -> list[str]:
    reasons: list[str] = []
    for module, digest in code.modules.items():
        try:
            raw = (code_root / module).read_bytes()
        except OSError:
            reasons.append("code_module_missing")
            continue
        if sha256_hex(raw) != digest:
            reasons.append("code_module_digest_mismatch")
    return reasons


def verify_review_package(
    document: object, *, raw_root: Path | None = None, code_root: Path | None = None
) -> list[str]:
    """Re-derive every digest from the package contents; the reasons it could not confirm.

    An empty list means the package is internally consistent. It is not a release permit,
    an edge claim or an execution permit, and it does not establish that the plan or the
    dataset existed before the window they describe.
    """
    if not isinstance(document, dict):
        return ["package_not_object"]
    reasons: list[str] = []
    if document.get("schema") != REVIEW_PACKAGE_SCHEMA:
        reasons.append("package_schema_mismatch")
    if document.get("execution_eligible") is not False:
        reasons.append("execution_eligible_not_false")
    if document.get("independence") != INDEPENDENCE:
        reasons.append("independence_overclaimed")
    if document.get("independent_time_proof") != INDEPENDENT_TIME_PROOF:
        reasons.append("independent_time_proof_overclaimed")
    for name in ("plan", "config", "data", "results"):
        reasons.extend(_binding_reasons(name, document.get(name)))
    manifest: ResearchInputManifest | None = None
    embedded, declared = document.get("input_manifest"), document.get("input_manifest_sha256")
    if not isinstance(embedded, dict) or not isinstance(declared, str):
        reasons.append("input_manifest_malformed")
    else:
        try:
            manifest = validate_manifest(embedded)
        except InputManifestRefused as refused:
            reasons.append(f"input_manifest:{refused.category}")
        else:
            if declared != manifest_digest(manifest):
                reasons.append("input_manifest_digest_mismatch")
            if canonical_json(manifest.model_dump(mode="json", by_alias=True)) != canonical_json(
                embedded
            ):
                reasons.append("input_manifest_not_canonical")
    code: CodeIdentity | None = None
    embedded_code, declared_code = document.get("code"), document.get("code_sha256")
    if not isinstance(embedded_code, dict) or not isinstance(declared_code, str):
        reasons.append("code_identity_malformed")
    else:
        try:
            code = CodeIdentity.model_validate(embedded_code)
        except ValidationError:
            reasons.append("code_identity_malformed")
        else:
            if declared_code != code_digest(code):
                reasons.append("code_identity_digest_mismatch")
    if document.get("package_sha256") != package_digest(document):
        reasons.append("package_digest_mismatch")
    body = {k: v for k, v in document.items() if k != "package_sha256"}
    try:
        typed = validate_package(document)
    except ReviewPackageRefused as refused:
        reasons.append(refused.category)
    else:
        if canonical_json(typed.model_dump(mode="json", by_alias=True)) != canonical_json(body):
            reasons.append("package_not_canonical")
    if raw_root is not None and manifest is not None:
        reasons.extend(_raw_reasons(manifest, raw_root))
    if code_root is not None and code is not None:
        reasons.extend(_code_reasons(code, code_root))
    return list(dict.fromkeys(reasons))
