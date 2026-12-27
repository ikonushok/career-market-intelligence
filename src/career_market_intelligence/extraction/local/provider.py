"""Translate trusted offline predictions into the shared evidence contract."""
from hashlib import sha256
from pathlib import Path

from . import LocalExtractor
from ..constraints import DURATION, duration_months
from ..core import ExtractionError, Mention, ProviderOutput
from ...domain.models import RequirementContext, RoleAssessment, RoleEvidence, TextEvidence, digest


def _span(start, quote):
    return TextEvidence(start=start, end=start + len(quote), quote=quote)


class BundleProvider:
    mode = "offline_bundle"
    provider_id = "local-extractor"
    prompt_version = "bundle-evidence-v1"

    def __init__(self, directory: Path):
        try:
            manifest = directory / "manifest.json"
            self.model_version = sha256(manifest.read_bytes()).hexdigest()
            self.model = LocalExtractor(directory)
            if sha256(manifest.read_bytes()).hexdigest() != self.model_version:
                raise ValueError("manifest_changed")
        except ImportError:
            raise ExtractionError("local_inference_dependencies_missing") from None
        except Exception:
            raise ExtractionError("invalid_local_bundle") from None
        self.rubric = self.model.rule.rubric
        self.taxonomy = self.model.rule.taxonomy
        self.config_fingerprint = digest([self.model_version, self.rubric.fingerprint,
                                          self.taxonomy.fingerprint, self.prompt_version])

    def _qualifier(self, entry, span):
        months = entry.get("minimum_months")
        if not (entry["qualified"] or months is not None or entry.get("proficiency")
                or entry.get("production_cue")):
            return None
        # Reduce to a duration only for an unambiguous single-skill minimum.
        if months and not (entry.get("proficiency") or entry.get("production_cue")):
            matches = list(DURATION.finditer(span.quote))
            rule = self.model.rule
            skills = {rule._skill_key(m) for m in rule.pattern.finditer(span.quote)}
            if (skills == {entry["skill"]} and len(matches) == 1
                    and duration_months(matches[0].group()) == months):
                return _span(span.start + matches[0].start(), matches[0].group())
        return span

    def _mention(self, entry):
        skill = entry["skill"]
        span = _span(entry["start"], entry["quote"])
        # Q5.2 predicts flags, not group membership or exact qualifier boundaries.
        # Keep the whole supporting clause. Never invent an OR group or a threshold.
        alternative = entry["alternative"] and entry["polarity"] == "positive"
        context = RequirementContext(
            kind="candidate_requirement",
            unresolved_alternative=span if alternative else None,
            condition=span if entry["conditional"] else None,
            qualifier=self._qualifier(entry, span),
        )
        return Mention(label=skill, category=self.model.rule.categories[skill],
                       start=span.start, end=span.end, quote=span.quote,
                       polarity=entry["polarity"], context=context,
                       requirement_level="unknown" if alternative else entry["level"])

    def _classify(self, vacancy, query, roles):
        region = vacancy.payload.region
        if query.region and not region:
            return "unknown", "region_unknown"
        if query.region and query.region.casefold() != region.casefold():
            return "irrelevant", "region_mismatch"
        if not roles:
            return "unknown", "no_evidence"
        if query.role.casefold() not in {role.casefold() for role in roles}:
            return "irrelevant", "other_role"
        return "relevant", "responsibility_match" if len(roles) == 1 else "mixed_responsibilities"

    def validate_output(self, vacancy, output, query):
        assessment = output.role_assessment
        if not assessment or assessment.rubric_fingerprint != self.rubric.fingerprint:
            raise ExtractionError("invalid_bundle_assessment")
        roles = ([assessment.primary_role] if assessment.primary_role else []) + assessment.secondary_roles
        if (not set(roles) <= set(self.model.roles.values())
                or set(roles) != {e.role for e in assessment.evidence}
                or (output.relevance, assessment.reason) != self._classify(vacancy, query, roles)):
            raise ExtractionError("invalid_bundle_assignment")
        for m in output.mentions:
            if (not m.context or m.context.kind != "candidate_requirement"
                    or self.model.rule.categories.get(m.label) != m.category):
                raise ExtractionError("invalid_bundle_requirement")

    def extract(self, vacancy, query):
        try:
            prediction = self.model.predict([vacancy])[vacancy.canonical_id]
            codes = prediction["roles"]
            roles = [self.model.roles[code] for code in codes]
            evidence = [RoleEvidence(role=self.model.roles[code], span=_span(start, quote))
                        for code in codes for start, quote in prediction["role_evidence"][code]]
            relevance, reason = self._classify(vacancy, query, roles)
            assessment = RoleAssessment(
                rubric_fingerprint=self.rubric.fingerprint, reason=reason, evidence=evidence,
                primary_role=roles[0] if len(roles) == 1 else None,
                secondary_roles=roles if len(roles) > 1 else [],
            )
            # Tags in prediction["mentions"] are not candidate requirements.
            mentions = ([self._mention(e) for e in prediction["requirements"]]
                        if relevance == "relevant" else [])
            return ProviderOutput(relevance=relevance, mentions=mentions, role_assessment=assessment)
        except Exception:
            raise ExtractionError("invalid_local_prediction") from None
