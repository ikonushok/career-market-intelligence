"""Role/requirement contracts and offline development cases, no real LLM."""
import json
import tempfile
import unittest
from pathlib import Path

from career_market_intelligence.analytics.market import analyze_snapshot, frequencies
from career_market_intelligence.domain.models import Query, Vacancy, VacancyInput, digest, utc_now
from career_market_intelligence.extraction.context import (
    ContextMockCloudProvider, ContextRuleProvider, ContextVocabulary, RoleRubric,
)
from career_market_intelligence.extraction.core import (
    ExtractionError, ProviderOutput, validate_evidence,
)
from career_market_intelligence.extraction.providers import (
    CloudModelConfig, STAGE2_TAXONOMY, LexicalProvider,
)
from career_market_intelligence.ingestion import ingest
from career_market_intelligence.sources.adapters import JSONFileAdapter
from career_market_intelligence.storage.sqlite import Repository

ROOT = Path(__file__).resolve().parents[1]
AI = "AI Engineering Leadership"
ML = "ML Engineering Leadership"
BUSINESS = "Business Coordination"
DUTY = "Responsibilities: lead the AI engineering team."


def vacancy(text, *, title="Miscellaneous position", region="Russia", id="context-1", source="synthetic"):
    payload = VacancyInput(source_id=id, title=title, description=text, region=region)
    return Vacancy(canonical_id=digest([source, id]), source_id=id, source=source,
                   version=1, content_hash=payload.content_hash(), payload=payload, collected_at=utc_now())


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.rubric = RoleRubric.load(ROOT / "examples/roles.json")
        self.provider = ContextRuleProvider(self.rubric)
        self.query = Query(role=AI, region="Russia")

    def get(self, text, **kwargs):
        v = vacancy(text, **kwargs)
        o = ProviderOutput.model_validate(self.provider.extract(v, self.query))
        return o, validate_evidence(v, o, STAGE2_TAXONOMY)

    def test_engineering_and_security_rubrics(self):
        cases = [
            ("DevOps Engineer", "настраивать CI/CD", "maintain CI/CD pipelines"),
            ("QA Engineer", "разрабатывать автотесты", "perform regression testing"),
            ("Cybersecurity Specialist", "анализировать события ИБ", "monitor security events"),
        ]
        for name in ("roles.json", "role_signals.json"):
            self.provider = ContextRuleProvider(RoleRubric.load(ROOT / "examples" / name))
            for role, ru, en in cases:
                self.query = Query(role=role)
                for duty in ("Обязанности: " + ru, "Responsibilities: " + en):
                    with self.subTest(name=name, role=role, duty=duty):
                        out, _ = self.get(duty)
                        self.assertEqual(out.relevance, "relevant")
                        self.assertEqual(out.role_assessment.primary_role, role)
                out, _ = self.get("Требования: " + ru, title="Junior " + role)
                self.assertNotEqual(out.relevance, "relevant")

    def test_compositional_duties_and_security_grade(self):
        self.provider = ContextRuleProvider(RoleRubric.load(ROOT / "examples/role_signals.json"))
        for role, duty in [
            ("DevOps Engineer", "Администрирование кластеров Kubernetes"),
            ("DevOps Engineer", "Настройка и поддержка CI/CD"),
            ("QA Engineer", "Составление тест-кейсов"),
            ("QA Engineer", "Проведение интеграционного тестирования"),
            ("Cybersecurity Specialist", "Мониторинг событий информационной безопасности"),
            ("Cybersecurity Specialist", "Обработка алертов SIEM"),
        ]:
            self.query = Query(role=role)
            for grade in ("Junior", "Senior"):
                with self.subTest(duty=duty, grade=grade):
                    out, _ = self.get("Обязанности: " + duty, title=grade + " " + role)
                    self.assertEqual(out.role_assessment.primary_role, role)
                    self.assertEqual(out.relevance, "relevant")
            out, _ = self.get("Обязанности: Поддержка пользователей.\nТребования: Kubernetes, SIEM, CI/CD, API.")
            self.assertNotEqual(out.relevance, "relevant")

    def test_title_does_not_decide_role(self):
        out, _ = self.get(DUTY, title="Project assistant")
        self.assertEqual(out.relevance, "relevant")
        self.assertEqual(out.role_assessment.primary_role, AI)
        self.assertEqual(out.role_assessment.evidence[0].span.quote, "lead the AI engineering team.")
        out, _ = self.get("Responsibilities: coordinate sales projects.\nAbout us: LLM platform.", title="AI Lead")
        self.assertEqual((out.relevance, out.role_assessment.primary_role), ("irrelevant", BUSINESS))
        out, _ = self.get("About us: lead the AI engineering team.\nRequirements: Python.", title="AI Lead")
        self.assertEqual(out.relevance, "unknown")

    def test_mixed_and_unknown_region(self):
        out, _ = self.get(DUTY + " Lead the ML engineering team.")
        self.assertEqual(out.relevance, "relevant")
        self.assertIsNone(out.role_assessment.primary_role)
        self.assertEqual(set(out.role_assessment.secondary_roles), {AI, ML})
        out, _ = self.get(DUTY + " Own the delivery of AI systems. Lead the ML engineering team.")
        self.assertEqual(out.role_assessment.primary_role, AI)
        self.assertEqual(out.role_assessment.secondary_roles, [ML])
        self.assertEqual(self.get(DUTY, region=None)[0].relevance, "unknown")
        self.assertEqual(self.get(DUTY, region="Elsewhere")[0].relevance, "irrelevant")

    def test_requirements_context_polarity_alternatives_and_conditions(self):
        text = (DUTY + " Build RAG solutions.\nAbout us: Kubernetes platform.\n"
                "Requirements:\nPython or SQL required.\nPyTorch is not required.\n"
                "LLM required if working on generation.\n3 years of MLOps experience.\n"
                "Preferred qualifications: CI/CD.\n")
        _, items = self.get(text)
        by = {x.canonical_skill_id: x for x in items}
        self.assertEqual(by["rag"].context.kind, "responsibility")
        self.assertEqual(by["kubernetes"].context.kind, "employer_context")
        self.assertEqual(by["rag"].polarity, "unknown")
        self.assertEqual(by["pytorch"].polarity, "negative")
        self.assertEqual(by["ci_cd"].requirement_level, "preferred")
        self.assertEqual(by["python"].context.alternative_group, by["sql"].context.alternative_group)
        self.assertIsNotNone(by["python"].context.alternative_group)
        self.assertEqual(by["python"].context.section.quote, "Requirements:")
        self.assertIsNotNone(by["llm"].context.condition)
        self.assertEqual(by["mlops"].context.qualifier.quote, "3 years")
        freq = {x["skill_id"]: x for x in frequencies({items[0].vacancy_id: items}, 1)}
        self.assertNotIn("rag", freq)
        self.assertNotIn("pytorch", freq)
        self.assertEqual(freq["python"]["required_count"], 0)
        self.assertEqual(freq["llm"]["required_count"], 0)

    def test_ambiguous_modality_and_negation(self):
        _, items = self.get(DUTY + "\nRequirements: Python not required, SQL required.\n"
                            "Python and SQL or RAG required.\nNo Kubernetes experience required.")
        for item in items[:2]:
            self.assertEqual(item.polarity, "unknown")
        for item in items[2:5]:
            self.assertEqual(item.requirement_level, "unknown")
        self.assertNotEqual(items[-1].polarity, "positive")

    def test_employer_text_inside_requirements_not_mandatory(self):
        _, items = self.get(DUTY+"\nRequirements: We use Kubernetes internally. Python required.")
        by={e.canonical_skill_id:e for e in items}
        self.assertEqual(by["kubernetes"].context.kind,"employer_context")
        self.assertEqual(by["kubernetes"].polarity,"unknown")
        self.assertEqual(by["python"].requirement_level,"required")

    def test_custom_rubric_not_product_roles(self):
        rubric = RoleRubric(version="generic", roles=[{"role":"Logistics",
            "description":"Own transport", "responsibility_phrases":["manage fleet scheduling"]}])
        vocab=ContextVocabulary(version="logistics-v1",aliases={"fleet routing":"routing"},
                                 categories={"routing":"technical"})
        p = ContextRuleProvider(rubric,vocab.taxonomy(),vocab.categories)
        v = vacancy("Responsibilities: manage fleet scheduling.\nRequirements: fleet routing.")
        out = ProviderOutput.model_validate(p.extract(v, Query(role="Logistics")))
        self.assertEqual(out.role_assessment.primary_role, "Logistics")
        self.assertEqual(out.relevance, "relevant")
        self.assertEqual(out.mentions[0].label,"routing")

    def test_multidomain_vocabulary_bounded_capacity(self):
        aliases={f"tool {i}": "tool" for i in range(639)}
        vocabulary=ContextVocabulary(version="extended", aliases=aliases,
                                     categories={"tool": "technical"})
        self.assertEqual(vocabulary.taxonomy().aliases["tool 638"], "tool")
        with self.assertRaises(ValueError):
            ContextVocabulary(version="too-large",
                              aliases={f"tool {i}": "tool" for i in range(751)},
                              categories={"tool": "technical"})

    def test_mock_wire_and_exact_citations(self):
        v = vacancy(DUTY + "\nRequirements: Python required.")
        def output(quote):
            return {"relevance":"relevant", "primary_role":AI, "secondary_roles":[],
                    "reason":"responsibility_match",
                    "role_evidence":[{"role":AI,"quote":quote}],
                    "mentions":[{"label":"python","quote":"Python required.","category":"technical",
                                 "requirement_level":"required","polarity":"positive",
                                 "kind":"candidate_requirement","section_quote":"Requirements:"}]}
        calls=[]
        def transport(req):
            calls.append(req)
            return {"choices":[{"finish_reason":"stop","message":{"content":json.dumps(output("lead the AI engineering team."))}}]}
        cfg = CloudModelConfig(service="mock", protocol="chat-json-schema", model="fixture", model_revision="v1")
        p = ContextMockCloudProvider(config=cfg, fixture_revision="test-v1", transport=transport, rubric=self.rubric)
        o = ProviderOutput.model_validate(p.extract(v, self.query))
        self.assertEqual(o.role_assessment.primary_role, AI)
        wire=json.loads(calls[0]["messages"][1]["content"])
        self.assertIn("role_rubric",wire)
        self.assertNotIn("responsibility_signals",wire["role_rubric"]["roles"][0])
        self.assertIn("actual technical", calls[0]["messages"][0]["content"])
        self.assertEqual(p.usage_fields(p.usage_checkpoint())["llm_calls"], 0)
        def invalid(_):
            return {"choices":[{"finish_reason":"stop","message":{"content":json.dumps(output("fabricated quote"))}}]}
        p = ContextMockCloudProvider(config=cfg, fixture_revision="test-v2", transport=invalid, rubric=self.rubric)
        with self.assertRaisesRegex(ExtractionError, "citation_mismatch"):
            p.extract(v, self.query)
        self.assertTrue(p.halted)

    def test_signal_validation_and_independent_local_groups(self):
        def rubric(action, obj, context=(), width=5):
            return RoleRubric(version="generic",roles=[dict(role="X",description="Generic role",
              responsibility_signals=[dict(action_terms=action,object_terms=obj,
                                          context_terms=context,max_span_tokens=width)])])
        for bad in ("a*", "manage.*", "(manage)", "a|b"):
            with self.assertRaises(ValueError):
                rubric([bad],["fleet"])
        with self.assertRaises(ValueError):
            rubric(["manage","MANAGE"],["fleet"])
        p=ContextRuleProvider(rubric(["manage*"],["fleet"],["transport"]))
        q=Query(role="X")
        def relevant(text):
            v=vacancy(text)
            return ProviderOutput.model_validate(p.extract(v,q)).relevance
        self.assertEqual(relevant("Tasks: manage transport fleet."),"relevant")
        self.assertEqual(relevant("Tasks: manage fleet, not for transport."),"unknown")
        self.assertEqual(relevant("Tasks: manage a team with extensive experience working in the transport fleet."),"unknown")
        self.assertEqual(relevant("Tasks: manage fleet. Transport."),"unknown")
        self.assertEqual(relevant("Tasks: manage fleet.\n\nTransport."),"unknown")
        self.assertEqual(relevant("Tasks: manage fleet without transport."),"unknown")
        self.assertEqual(relevant("Requirements: manage transport fleet."),"unknown")
        self.assertEqual(relevant("Our stack: manage transport fleet."),"unknown")
        overlap=ContextRuleProvider(rubric(["design"],["design"]))
        self.assertEqual(ProviderOutput.model_validate(overlap.extract(vacancy("Tasks: design."),q)).relevance,"unknown")

    def test_wrapped_quote_exact_and_no_cross_page_join(self):
        text = DUTY + "\nRequirements: experience with large language\nmodels."
        _, items = self.get(text)
        self.assertEqual(len(items),1)
        skill = items[0]
        self.assertEqual(skill.canonical_skill_id,"llm")
        self.assertEqual(text[skill.start:skill.end], skill.text_span)
        self.assertIn("language\nmodels",skill.text_span)
        _, items = self.get(DUTY+"\nRequirements: experience with large language\n\nmodels.")
        self.assertEqual(items,[])
        o,_=self.get("Responsibilities: lead the AI engineering\nteam.")
        self.assertEqual(o.relevance,"relevant")
        self.assertIn("engineering\nteam",o.role_assessment.evidence[0].span.quote)
        o,_=self.get("Responsibilities: lead the AI engineering\n\nteam.")
        self.assertEqual(o.relevance,"unknown")

    def test_flexible_taxonomy_alias_collision_fails_closed(self):
        vocab=ContextVocabulary(version="ambiguity",aliases={"data base":"alpha","data-base":"beta"},
                                 categories={"alpha":"technical","beta":"technical"})
        p=ContextRuleProvider(self.rubric,vocab.taxonomy(),vocab.categories)
        def labels(text):
            return [m.label for m in ProviderOutput.model_validate(p.extract(vacancy(DUTY+"\nRequirements: "+text),self.query)).mentions]
        self.assertEqual(labels("data base."),["alpha"])
        self.assertEqual(labels("data-base."),["beta"])
        self.assertEqual(labels("data–base."),[])

    def test_original_rubric_identity_and_signal_cache_namespace(self):
        old=json.loads((ROOT/"examples/roles.json").read_text())
        self.assertEqual(self.rubric.fingerprint,digest(old))
        altered=RoleRubric.load(ROOT/"examples/role_signals.json")
        self.assertNotEqual(ContextRuleProvider(altered).config_fingerprint,self.provider.config_fingerprint)
        self.assertEqual(self.provider.model_version,"context-rules-v9")

    def test_pdf_wrapped_explicit_heading(self):
        from career_market_intelligence.extraction.context import clauses
        text = ("Основные вызовы и задачи:\nРазработка моделей.\n"
                "Ты идеально нам подходишь, если у тебя\nесть:\nОпыт Python.")
        items = list(clauses(text, pdf_layout=True))
        self.assertEqual([(k, d) for _, _, k, d, _ in items],
                         [("responsibility", "unknown"), ("candidate_requirement", "unknown")])
        self.assertEqual(items[1][4].quote, "Ты идеально нам подходишь, если у тебя\nесть:")
        for offset, chunk, _, _, heading in items:
            self.assertEqual(text[offset:offset+len(chunk)], chunk)
            self.assertTrue(heading.matches(text))
        # Non-PDF and explicit paragraph breaks must not become headings.
        self.assertFalse(any(h and "подходишь" in h.quote for *_, h in clauses(text)))
        text = text.replace("тебя\nесть", "тебя\n\nесть")
        self.assertFalse(any(h and "подходишь" in h.quote for *_, h in clauses(text, pdf_layout=True)))

    def test_pdf_colon_continuation_does_not_reset_duties(self):
        from career_market_intelligence.extraction.context import clauses
        text = ("Обязанности:\nНастраивать уведомления по событиям и распределять их по направлениям\n"
                "    защиты: почтовая и сетевая безопасность.\nПроводить аудиты.\n"
                "Требования:\nPython.")
        items = list(clauses(text, pdf_layout=True))
        self.assertEqual([x[2] for x in items],
                         ["responsibility", "responsibility", "candidate_requirement"])
        self.assertIn("защиты:", items[0][1])
        self.assertTrue(items[0][4].matches(text))

    def test_pdf_print_metadata_does_not_reset_requirement_heading(self):
        from career_market_intelligence.domain.models import DocumentProvenance
        page1 = DUTY+"\nRequirements:\nPython.\nhttps://example.test/position 1/2"
        page2 = "01.01.2020, 10:00          Example position\nSQL.\nhttps://example.test/position 2/2"
        text = page1+"\n\n"+page2
        document = DocumentProvenance(raw_sha256="a"*64,parser="fixture",
          config_fingerprint="b"*64,normalization_version="test",
          page_spans=[dict(page=1,start=0,end=len(page1)),
                      dict(page=2,start=len(page1)+2,end=len(text))])
        row=VacancyInput(source_id="context-print-meta",title="Neutral",description=text,region="Russia",document=document)
        v=Vacancy(canonical_id=digest(["synthetic",row.source_id]),source="synthetic",source_id=row.source_id,
                  version=1,content_hash=row.content_hash(),payload=row,collected_at=utc_now())
        output=ProviderOutput.model_validate(self.provider.extract(v,self.query))
        skills={e.canonical_skill_id:e for e in validate_evidence(v,output,STAGE2_TAXONOMY)}
        self.assertEqual(set(skills),{"python","sql"})
        self.assertEqual(skills["sql"].requirement_level,"required")
        self.assertEqual(skills["sql"].page_locations[0].page,2)
        self.assertEqual(skills["sql"].text_span,"SQL.")

    def test_adjacent_duty_scope_opt_in_and_negative_controls(self):
        r=RoleRubric(version="generic",roles=[
           dict(role="Architecture",description="Architecture",responsibility_phrases=["design transport architecture"]),
           dict(role="Leadership",description="Team lead",responsibility_signals=[
               dict(action_terms=["manage*"],object_terms=["team"],context_terms=["transport"],
                    context_scope="adjacent_duty",max_action_object_tokens=4,
                    excluded_terms=["manage sales team"])])])
        p=ContextRuleProvider(r);q=Query(role="Leadership")
        def result(text):
            v=vacancy(text);o=ProviderOutput.model_validate(p.extract(v,q))
            validate_evidence(v,o,STAGE2_TAXONOMY)
            return o
        o=result("Tasks: manage a team. Design transport architecture.")
        self.assertEqual(o.relevance,"relevant")
        self.assertIn("manage a team. Design transport architecture.",
                      [e.span.quote for e in o.role_assessment.evidence if e.role=="Leadership"])
        self.assertEqual(result("Tasks: manage a team.\n\nDesign transport architecture.").relevance,"irrelevant")
        self.assertEqual(result("Tasks: manage a team. About us: transport architecture.").relevance,"unknown")
        self.assertEqual(result("Tasks: manage sales team. Design transport architecture.").relevance,"irrelevant")
        self.assertEqual(result("Tasks: manage a complicated service used by an unrelated team. Design transport architecture.").relevance,"irrelevant")
        self.assertEqual(result("Requirements: manage a team. Tasks: design transport architecture.").relevance,"irrelevant")

    def test_nested_requirement_heading_or_list_and_shared_qualifier(self):
        text = DUTY+"\nТребования к кандидату:\nPython: практический опыт.\nSQL."
        _,items=self.get(text)
        by={e.canonical_skill_id:e for e in items}
        self.assertEqual(by["python"].requirement_level,"required")
        self.assertEqual(by["sql"].requirement_level,"required")
        self.assertEqual(by["python"].context.qualifier.quote,"практический опыт")
        _,items=self.get(DUTY+"\nRequirements: one of Python, SQL or PyTorch required.")
        groups={e.context.alternative_group for e in items}
        self.assertEqual({e.canonical_skill_id for e in items},{"python","sql","pytorch"})
        self.assertEqual(len(groups),1);self.assertNotIn(None,groups)
        _,items=self.get(DUTY+"\nОбязательные требования: уверенное владение Python и SQL.")
        self.assertEqual({e.requirement_level for e in items},{"required"})
        self.assertEqual({e.context.qualifier.quote for e in items},{"уверенное владение"})

    def test_rubric_defaults_do_not_change_old_structured_identity(self):
        raw=json.loads((ROOT/"examples/role_signals.json").read_text())
        rubric=RoleRubric.model_validate(raw)
        self.assertEqual(rubric.fingerprint,digest(raw))
        self.assertEqual(rubric.config_data(),raw)

    def test_primary_votes_by_distinct_duties_not_alias_count(self):
        rubric = RoleRubric(version="generic",roles=[
            dict(role="Operations",description="Operate services",responsibility_phrases=[
                "manage transport", "manage transport routes", "transport routes"]),
            dict(role="Architecture",description="Design services",responsibility_phrases=[
                "design service architecture", "design warehouse layout"])])
        provider=ContextRuleProvider(rubric)
        q=Query(role="Operations")
        def result(text):
            v=vacancy(text)
            o=ProviderOutput.model_validate(provider.extract(v,q))
            validate_evidence(v,o,STAGE2_TAXONOMY)
            return o.role_assessment
        text=("Tasks: manage transport routes. Manage transport routes. "
              "Design service architecture. Design warehouse layout.")
        self.assertEqual(result(text).primary_role,"Architecture")
        self.assertIsNone(result("Tasks: manage transport routes. Design service architecture.").primary_role)
        self.assertEqual(result("Tasks: manage transport routes.").primary_role,"Operations")

    def test_explicit_choice_lists_scope_and_unknown_options(self):
        for clause in ("Python, SQL or PyTorch required.", "Python and/or SQL.",
                       "Python и/или SQL.", "at least one of Python / SQL."):
            _,items=self.get(DUTY+"\nRequirements: "+clause)
            self.assertGreaterEqual(len({x.canonical_skill_id for x in items}),2)
            groups={x.context.alternative_group for x in items}
            self.assertEqual(len(groups),1);self.assertNotIn(None,groups)
            self.assertTrue(all(x.requirement_level=="required" for x in items))
        for clause in ("Python / SQL.", "Python or another language.",
                       "Python or SQL, or an equivalent.", "one of Python, SQL, Zig.",
                       "Python and SQL or RAG."):
            _,items=self.get(DUTY+"\nRequirements: "+clause)
            self.assertTrue(items)
            self.assertTrue(all(x.context.alternative_group is None and x.requirement_level=="unknown" for x in items))

    def test_alternative_shared_qualification_and_ambiguous_suffix(self):
        _,items=self.get(DUTY+"\nRequirements: 3 years Python or SQL.")
        self.assertEqual({x.context.qualifier.quote for x in items},{"3 years"})
        self.assertTrue(all(x.context.alternative_group and x.requirement_level=="required" for x in items))
        _,items=self.get(DUTY+"\nRequirements: Python or SQL 3 years.")
        self.assertTrue(all(x.context.alternative_group and not x.context.qualifier
                            and x.requirement_level=="unknown" for x in items))

    def test_local_qualifier_and_preference_do_not_leak_to_neighbors(self):
        _,items=self.get(DUTY+"\nRequirements: Python (3 years), SQL (preferred).")
        by={x.canonical_skill_id:x for x in items}
        self.assertEqual(by["python"].context.qualifier.quote,"3 years")
        self.assertEqual(by["python"].requirement_level,"required")
        self.assertIsNone(by["sql"].context.qualifier)
        self.assertEqual(by["sql"].requirement_level,"preferred")
        _,items=self.get(DUTY+"\nRequirements: 3 years Python, 2 years SQL.")
        self.assertEqual({x.canonical_skill_id:x.context.qualifier.quote for x in items},
                         {"python":"3 years","sql":"2 years"})
        self.assertTrue(all(x.requirement_level=="required" for x in items))
        _,items=self.get(DUTY+"\nНаши ожидания: знание SQL.")
        self.assertEqual(items[0].requirement_level,"unknown")

    def test_heading_variants_and_candidate_cues_inside_duty_section(self):
        _,items=self.get("Ваши обязанности?\nLead the AI engineering team.\n"
                         "Обязательные навыки?\nPython.\nБудет преимуществом: SQL.")
        by={x.canonical_skill_id:x for x in items}
        self.assertEqual(by["python"].requirement_level,"required")
        self.assertEqual(by["sql"].requirement_level,"preferred")
        _,items=self.get(DUTY+"\n3 years experience with MLOps.")
        self.assertEqual(items[0].context.kind,"candidate_requirement")
        self.assertEqual(items[0].context.qualifier.quote,"3 years")

    def test_unresolved_choice_preserves_evidence_but_not_independent_must(self):
        from career_market_intelligence.analytics.market import requirement_breakdown
        v=vacancy(DUTY+"\nRequirements: Python or another language.")
        output=ProviderOutput.model_validate(self.provider.extract(v,self.query))
        items=validate_evidence(v,output,STAGE2_TAXONOMY)
        item=items[0]
        self.assertEqual(item.context.unresolved_alternative.quote,"or")
        self.assertIsNone(item.context.alternative_group)
        self.assertEqual(item.requirement_level,"unknown")
        freq=frequencies({v.canonical_id:items},1)
        self.assertEqual(freq[0]["required_count"],0)
        tags=requirement_breakdown({v.canonical_id:items},1)
        self.assertEqual(tags[0]["counts"]["alternative_unresolved"],1)
        invalid=output.model_copy(deep=True)
        invalid.mentions[0].requirement_level="required"
        with self.assertRaisesRegex(ExtractionError,"invalid_unresolved_alternative"):
            validate_evidence(v,invalid,STAGE2_TAXONOMY)

    def test_pdf_date_without_time_and_indented_wrap(self):
        from career_market_intelligence.domain.models import DocumentProvenance
        page1="Tasks:\nDesign a platform for training, deployment and operation of\n        AI models.\nhttps://example.test/position 1/2"
        page2="01.01.2020, Vacancy lead the AI engineering team.\nRequirements:\nSQL."
        text=page1+"\n\n"+page2
        document=DocumentProvenance(raw_sha256="a"*64,parser="fixture",
          config_fingerprint="b"*64,normalization_version="test",
          page_spans=[dict(page=1,start=0,end=len(page1)),
                      dict(page=2,start=len(page1)+2,end=len(text))])
        row=VacancyInput(source_id="context-layout-v5",title="Neutral",description=text,region="Russia",document=document)
        v=Vacancy(canonical_id=digest(["synthetic",row.source_id]),source="synthetic",source_id=row.source_id,
                  version=1,content_hash=row.content_hash(),payload=row,collected_at=utc_now())
        rub=RoleRubric(version="generic",roles=[
            dict(role="Architect",description="Architecture",responsibility_signals=[
                dict(action_terms=["design"],object_terms=["platform"],context_terms=["ai models"])]),
            dict(role="Lead",description="Leadership",responsibility_phrases=["lead the AI engineering team"])])
        p=ContextRuleProvider(rub)
        o=ProviderOutput.model_validate(p.extract(v,Query(role="Architect")))
        self.assertEqual(o.role_assessment.primary_role,"Architect")
        self.assertNotIn("Lead",o.role_assessment.secondary_roles)
        self.assertEqual(o.role_assessment.evidence[0].span.quote,
                         "Design a platform for training, deployment and operation of\n        AI models.")
        self.assertEqual(validate_evidence(v,o,STAGE2_TAXONOMY)[0].page_locations[0].page,2)

    def test_explicit_conjunction_of_closed_alternative_groups(self):
        _,items=self.get(DUTY+"\nRequirements: (Python or SQL) and (RAG or MLOps).")
        groups={}
        for item in items:
            self.assertEqual(item.requirement_level,"required")
            groups.setdefault(item.context.alternative_group,set()).add(item.canonical_skill_id)
        self.assertNotIn(None,groups)
        self.assertEqual({frozenset(x) for x in groups.values()},
                         {frozenset(("python","sql")),frozenset(("rag","mlops"))})
        self.assertEqual(len(groups),2)
        _,items=self.get(DUTY+"\nRequirements: (Python or Zig) and SQL.")
        by={e.canonical_skill_id:e for e in items}
        self.assertTrue(by["python"].context.unresolved_alternative)
        self.assertEqual(by["python"].requirement_level,"unknown")
        self.assertEqual(by["sql"].requirement_level,"required")
        self.assertIsNone(by["sql"].context.alternative_group)

    def test_unsupported_nested_or_and_unmapped_leading_branch(self):
        for clause in ("Python or (SQL and RAG).","Zig, Python or SQL.",
                       "Python and SQL or RAG.", "(Python and SQL) or RAG."):
            _,items=self.get(DUTY+"\nRequirements: "+clause)
            self.assertTrue(items)
            self.assertTrue(all(x.context.alternative_group is None and x.requirement_level=="unknown" for x in items))
        _,items=self.get(DUTY+"\nRequirements: experience with Python or with SQL.")
        self.assertTrue(all(x.context.alternative_group is not None for x in items))

    def test_scoped_required_preferred_negative_and_durations(self):
        _,items=self.get(DUTY+"\nRequirements: Python required, SQL preferred.")
        self.assertEqual({x.canonical_skill_id:x.requirement_level for x in items},
                         {"python":"required","sql":"preferred"})
        _,items=self.get(DUTY+"\nRequirements: Python (not required), SQL (preferred).")
        by={x.canonical_skill_id:x for x in items}
        self.assertEqual(by["python"].polarity,"negative")
        self.assertEqual(by["sql"].requirement_level,"preferred")
        _,items=self.get(DUTY+"\nRequirements: 3 years of Python and 2 years of SQL.")
        self.assertEqual({x.canonical_skill_id:x.context.qualifier.quote for x in items},
                         {"python":"3 years","sql":"2 years"})

    def test_long_non_candidate_keeps_exact_mentions_and_role_evidence(self):
        text=("Responsibilities: "+"general work description "*30+
              "lead the AI engineering team.\nAbout us: "+"company background "*35+"Kubernetes.")
        out,items=self.get(text)
        self.assertEqual(out.role_assessment.primary_role,AI)
        self.assertEqual(out.role_assessment.evidence[0].span.quote,"lead the AI engineering team")
        by={x.canonical_skill_id:x for x in items}
        self.assertEqual(by["kubernetes"].text_span,"Kubernetes")
        self.assertEqual(by["kubernetes"].context.kind,"employer_context")
        self.assertEqual(by["kubernetes"].polarity,"unknown")
        # Never silently drop or truncate an irreducible long requirement.
        with self.assertRaisesRegex(ExtractionError,"context_clause_limit"):
            self.get(DUTY+"\nRequirements: Python "+"unresolved detailed scope "*25+".")

    def test_nested_requirement_scope_and_minimum_preference(self):
        _,items=self.get(DUTY+"\nRequirements:\nTechnical skills:\nPython.\n"
                         "Preferred qualifications:\nSoft skills:\n3+ years SQL.")
        by={x.canonical_skill_id:x for x in items}
        self.assertEqual(by["python"].requirement_level,"required")
        self.assertEqual(by["python"].context.section.quote,"Requirements:")
        self.assertEqual(by["sql"].requirement_level,"preferred")
        _,items=self.get(DUTY+"\nНаши ожидания: опыт Python от 3 лет.")
        self.assertEqual(items[0].requirement_level,"required")
        _,items=self.get(DUTY+"\nRequirements: 3 years experience with Python in production.")
        self.assertEqual(items[0].requirement_level,"required")
        self.assertEqual(items[0].context.qualifier.quote,"3 years experience with Python in production")

    def test_heading_and_inline_bullet_detail(self):
        _,items=self.get(DUTY+"\nОбязательные требования к кандидату:\n"
                         "• Опыт коммерческой работы: Python.\nSQL.")
        self.assertEqual({x.canonical_skill_id:x.requirement_level for x in items},
                         {"python":"required","sql":"required"})
        out,_=self.get("Перед кандидатом мы ставим следующие задачи:\nlead the AI engineering team.")
        self.assertEqual(out.role_assessment.primary_role,AI)

    def test_repeated_candidate_anchors_keep_local_scope(self):
        _,items=self.get(DUTY+"\nRequirements: опыт разработки Python, знание SQL, RAG, базовые знания Kubernetes.")
        by={x.canonical_skill_id:x for x in items}
        self.assertEqual(by["python"].context.qualifier.quote,"опыт разработки")
        self.assertIsNone(by["sql"].context.qualifier)
        self.assertIsNone(by["rag"].context.qualifier)
        self.assertEqual(by["kubernetes"].context.qualifier.quote,"базовые знания")
        self.assertTrue(all(x.requirement_level=="required" for x in items))
        _,items=self.get(DUTY+"\nНаши ожидания: знание Python, владение SQL.")
        self.assertTrue(all(x.requirement_level=="unknown" for x in items))

    def test_ambiguous_advantages_heading_uses_candidate_parent_and_cue(self):
        _,items=self.get(DUTY+"\nRequirements: Python.\nПреимущества:\nУчастие в пилотах SQL или RAG.\nДоступ к Kubernetes.")
        by={x.canonical_skill_id:x for x in items}
        self.assertEqual(by["sql"].requirement_level,"preferred")
        self.assertEqual(by["sql"].context.alternative_group,by["rag"].context.alternative_group)
        self.assertIsNotNone(by["sql"].context.alternative_group)
        self.assertEqual(by["kubernetes"].context.kind,"employer_context")
        _,items=self.get(DUTY+"\nAbout us: we develop software.\nПреимущества: знание SQL.")
        self.assertEqual(items[0].context.kind,"employer_context")

    def test_paired_choice_and_open_tail_do_not_create_false_group(self):
        _,items=self.get(DUTY+"\nRequirements: либо Python, либо SQL.")
        self.assertTrue(all(x.context.alternative_group and x.requirement_level=="required" for x in items))
        for clause in ("Zig and Python or SQL.","Python or SQL and Zig.","Python or SQL etc.", "for example Python or SQL."):
            _,items=self.get(DUTY+"\nRequirements: "+clause)
            self.assertTrue(all(x.requirement_level=="unknown" and not x.context.alternative_group for x in items))

    def test_nearby_duty_requires_explicit_anchor_not_transitive(self):
        rubric=RoleRubric(version="nearby-test",roles=[
            {"role":"Engineer","description":"Implement automation","responsibility_phrases":["build automation systems"]},
            {"role":"Supervisor","description":"Lead engineering","responsibility_signals":[
                {"action_terms":["lead"],"object_terms":["engineering team"],"context_terms":["automation"],
                 "context_scope":"nearby_duty","max_action_object_tokens":4}]}])
        p=ContextRuleProvider(rubric)
        def result(desc):
            return ProviderOutput.model_validate(p.extract(vacancy(desc),Query(role="Supervisor")))
        good=result("Responsibilities: lead the engineering team; design technical plans; build automation systems.")
        self.assertEqual(good.relevance,"relevant")
        self.assertTrue(any("lead the engineering team; design technical plans; build automation systems."==x.span.quote for x in good.role_assessment.evidence))
        bad=result("Responsibilities: lead the engineering team; Requirements: Python; Responsibilities: build automation systems.")
        self.assertNotEqual(bad.relevance,"relevant")

    def test_duty_noun_inline_colon_retains_section_without_inventing_one(self):
        o,_=self.get("Responsibilities:\nСоздание команды: планирование.\nlead the AI engineering team.")
        self.assertEqual(o.role_assessment.primary_role,AI)
        self.assertIn("lead the AI engineering team.",[x.span.quote for x in o.role_assessment.evidence])
        o,_=self.get("About us: Создание команды: планирование.\nlead the AI engineering team.")
        self.assertIsNone(o.role_assessment.primary_role)

    def test_atoms_exact_action_duration_and_level(self):
        _,items=self.get(DUTY+"\nRequirements: experience with Python. At least 18 months of SQL. Advanced RAG. 3 years of MLOps.")
        by={e.canonical_skill_id:e.context.atom for e in items}
        self.assertEqual(by["python"].action,"experience")
        self.assertEqual(by["python"].skill_span.quote,"Python")
        self.assertEqual(by["sql"].minimum_months,18)
        self.assertEqual(by["rag"].proficiency,"advanced")
        self.assertIsNone(by["mlops"].minimum_months)

    def test_logic_nested_unknown_and_plus_regressions(self):
        for clause,kinds,modality in [
            ("Python or (SQL and RAG).",["skill","skill","skill","and","or"],"required"),
            ("Python or Zig.",["skill","unknown","or"],"required"),
            ("Python + Zig.",["skill","unknown","and"],"required"),
            ("Zig + Python or SQL.",["unknown"],"unknown"),
            ("Python or SQL + Zig.",["unknown"],"unknown"),
            ("Python and SQL or RAG.",["unknown"],"unknown"),
            ("Python or Zig preferred.",["skill","unknown","or"],"preferred"),
        ]:
            with self.subTest(clause=clause):
                _,items=self.get(DUTY+"\nRequirements: "+clause)
                self.assertTrue(items)
                logic=items[0].context.expression
                self.assertIsNotNone(logic)
                self.assertEqual([n.kind for n in logic.nodes],kinds)
                self.assertEqual(logic.modality,modality)
                self.assertTrue(all(e.context.expression==logic and e.context.alternative_group is None for e in items))
                self.assertTrue(all(f["required_count"]==0 for f in frequencies({items[0].vacancy_id:items},1)))

    def test_expression_rejects_missing_member_and_forged_operator(self):
        v=vacancy(DUTY+"\nRequirements: Python or (SQL and RAG).")
        out=ProviderOutput.model_validate(self.provider.extract(v,self.query))
        incomplete=out.model_copy(update={"mentions":out.mentions[:-1]})
        with self.assertRaisesRegex(ExtractionError,"incomplete_expression_membership"):
            validate_evidence(v,incomplete,STAGE2_TAXONOMY)
        raw=out.model_dump()
        for m in raw["mentions"]:
            m["context"]["expression"]["nodes"][-1]["kind"]="and"
        with self.assertRaisesRegex(ExtractionError,"logic_operator_citation_mismatch"):
            validate_evidence(v,ProviderOutput.model_validate(raw),STAGE2_TAXONOMY)
        raw=out.model_dump()
        raw["mentions"][0]["context"]["atom"]["skill_id"]="sql"
        with self.assertRaisesRegex(ExtractionError,"invalid_requirement_atom"):
            validate_evidence(v,ProviderOutput.model_validate(raw),STAGE2_TAXONOMY)

    def test_duty_block_requires_same_explicit_section_and_direct_anchor(self):
        rubric=RoleRubric(version="block-test",roles=[
            {"role":"Engineer","description":"Implement automation","responsibility_phrases":["build automation systems"]},
            {"role":"Supervisor","description":"Lead engineering","responsibility_signals":[
                {"action_terms":["lead"],"object_terms":["engineering team"],"context_terms":["automation"],
                 "context_scope":"duty_block","max_action_object_tokens":4}]}])
        p=ContextRuleProvider(rubric)
        def result(desc):return ProviderOutput.model_validate(p.extract(vacancy(desc),Query(role="Supervisor")))
        self.assertEqual(result("Responsibilities: lead the engineering team; design technical plans; review code; build automation systems.").relevance,"relevant")
        self.assertNotEqual(result("Responsibilities: lead the engineering team; design technical plans; Requirements: Python; Responsibilities: build automation systems.").relevance,"relevant")

    def test_pipeline_cache_role_override_and_explicit_local_authorization(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            f = root / "input.json"
            f.write_text(json.dumps([vacancy(DUTY+"\nRequirements: Python required.").payload.model_dump(mode="json")]))
            repo=Repository(root/"market.sqlite3")
            run=ingest(JSONFileAdapter(f,"synthetic"),repo)
            first=analyze_snapshot(repo,run.run_id,self.provider,STAGE2_TAXONOMY,target_role=AI)
            self.assertEqual(first["denominator"],1)
            self.assertEqual(first["requirement_breakdown"][0]["counts"]["level:required"],1)
            second=analyze_snapshot(repo,run.run_id,self.provider,STAGE2_TAXONOMY,target_role=AI)
            self.assertEqual(second["counts"]["cache_hits"],1)
            other=analyze_snapshot(repo,run.run_id,self.provider,STAGE2_TAXONOMY,target_role=ML)
            self.assertEqual((other["counts"]["cache_hits"],other["denominator"]),(0,0))
            real=ingest(JSONFileAdapter(f,"authorized_local"),repo)
            with self.assertRaisesRegex(ExtractionError, "synthetic_only"):
                analyze_snapshot(repo,real.run_id,self.provider,STAGE2_TAXONOMY,target_role=AI)
            allowed=analyze_snapshot(repo,real.run_id,self.provider,STAGE2_TAXONOMY,target_role=AI,confirm_authorized_offline=True)
            self.assertEqual(allowed["denominator"],1)
            with self.assertRaisesRegex(ExtractionError, "synthetic_only"):
                analyze_snapshot(repo,real.run_id,LexicalProvider(),STAGE2_TAXONOMY)
