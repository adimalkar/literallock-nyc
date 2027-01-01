"""Synthetic unit fixtures test logic only; never presented as NYC evidence."""
import json
from types import SimpleNamespace
import pytest
from contracts import InspectionGroup, SearchHit, ModelAnswer
from scope import make_query, admission
from evidence import fuse, select_bundle
from recovery import recover
from answer import validate_answer
from demo import run
from resolve import auto_scope


def group(**updates):
    values = dict(group_id="unit-source", camis="00123456", inspection_date_key="2026-01-01",
                  inspection_type="unit-type", body="Recorded unit fixture description.", raw_row_ids=["unit-row"])
    return InspectionGroup(**(values | updates))


def query():
    return make_query("Explain recorded findings", "00123456", "2026-01-01", "unit-type")


def model_answer(**claim_updates):
    claim = dict(text="Recorded unit fixture description.", camis="00123456", inspection_date_key="2026-01-01",
                 inspection_type="unit-type", source_ids=["unit-source"],
                 excerpts=[dict(source_id="unit-source", quote="Recorded unit fixture description.")])
    return ModelAnswer.model_validate(dict(claims=[claim | claim_updates], gaps=[], overall_status="supported",
        assessments=[dict(requirement_id=r, status="supported", source_ids=["unit-source"], reason="fixture") for r in query().requirements]))


@pytest.mark.parametrize("updates,reason", [({"camis": "00123457"}, "ENTITY_MISMATCH"),
    ({"inspection_date_key": "2026-01-02"}, "DATE_MISMATCH"),
    ({"inspection_type": "another"}, "TYPE_MISMATCH"), ({"scope_status": "ambiguous"}, "SCOPE_UNKNOWN")])
def test_exact_scope_overrides_relevance(updates, reason):
    assert admission(query(), group(**updates)) == (False, reason)


def test_identity_and_routing():
    assert query().camis == "00123456"
    assert query().lexical_weight == .7
    assert make_query("pest paraphrase").semantic_weight == .7
    with pytest.raises(ValueError):
        make_query("findings", "00123456")


def test_independent_ranks_and_fusion():
    a, b = group(), group(group_id="b", camis="00123457")
    lexical = [SearchHit(group_id=a.group_id, rank=1, score=100, group=a)]
    semantic = [SearchHit(group_id=b.group_id, rank=1, score=.99, group=b)]
    rows = fuse(query(), lexical, semantic)
    assert rows[0]["fused_score"] == .7 / 61
    assert "semantic_rank" not in rows[0]
    assert select_bundle(rows)[0] == [a]


def test_recovery_is_one_round_and_distinguishes_failure():
    class Elastic:
        def search(self, **kwargs):
            assert kwargs["query"]["bool"]["filter"][0] == {"term": {"camis": "00123456"}}
            return {"hits": {"total": {"value": 0}, "hits": []}}
    counters = dict(recovery_rounds=0, recovery_logical=0, elastic_logical=0)
    rows, gaps, total = recover(Elastic(), "owned", query(), counters)
    assert total == 0 and "LOOKUP_EMPTY" in gaps[0]
    with pytest.raises(RuntimeError):
        recover(Elastic(), "owned", query(), counters)
    class Broken:
        def search(self, **kwargs):
            raise TimeoutError()
    _, gaps, total = recover(Broken(), "owned", query(), dict(recovery_rounds=0, recovery_logical=0, elastic_logical=0))
    assert total is None and "LOOKUP_FAILED" in gaps[0]


@pytest.mark.parametrize("updates", [dict(camis="00123457"), dict(source_ids=["missing"]),
    dict(excerpts=[dict(source_id="unit-source", quote="invented quote")]),
    dict(text="All violations are listed."), dict(text="CAMIS 00123457 recorded this finding.")])
def test_invalid_claims_never_render(updates):
    claims, gaps, status = validate_answer(model_answer(**updates), query(), [group()])
    assert claims == [] and status == "insufficient" and gaps


def test_valid_quote_retained_with_sampling_limit():
    claims, gaps, status = validate_answer(model_answer(), query(), [group()])
    assert len(claims) == 1 and status == "partial"
    assert any("SNAPSHOT_LIMITED" in g for g in gaps)


def test_end_to_end_one_chat_and_two_initial_calls():
    class Chat:
        calls = 0
        def parse(self, **kwargs):
            self.calls += 1
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=model_answer()))])
    client = SimpleNamespace(chat=Chat())
    def search(q, limit):
        return [SearchHit(group_id="unit-source", rank=1, group=group())]
    result = run(query(), search, search, None, "owned", client, "unit-model")
    assert result.counters == dict(elastic_logical=2, recovery_logical=0, recovery_rounds=0, mistral_chat=1)
    assert client.chat.calls == 1 and len(result.claims) == 1


def test_truncation_is_explicit():
    bundle, gaps = select_bundle([dict(accepted=True, group=group())], max_chars=8)
    assert len(bundle[0].body) == 8 and bundle[0].coverage == "excerpted" and gaps


def test_raw_scope_substitution_rejected():
    source = group(raw_rows=[dict(row_id="unit-row", fields=dict(camis="00123457",
        inspection_date="2026-01-01T00:00:00", inspection_type="unit-type"))])
    claims, gaps, status = validate_answer(model_answer(), query(), [source])
    assert not claims and any("CLAIM_SCOPE_MISMATCH" in g for g in gaps)


def test_missing_row_provenance_rejected():
    claims, gaps, status = validate_answer(model_answer(), query(), [group(raw_row_ids=[])])
    assert not claims and any("PROVENANCE_MISSING" in g for g in gaps)


def test_missing_first_pass_recovers_exact_group_without_inventing_rank():
    class Elastic:
        def search(self, **kwargs):
            return {"hits": {"total": {"value": 1}, "hits": [{"_source": group().model_dump()}]}}
    r = run(query(), lambda q, limit: [], lambda q, limit: [], Elastic(), "owned")
    assert len(r.evidence) == 1
    assert r.counters["elastic_logical"] == 3 and r.counters["recovery_rounds"] == 1
    assert r.candidates[0]["provenance"] == "exact_recovery"
    assert "lexical_rank" not in r.candidates[0]


def test_malformed_model_uses_source_only_without_repair():
    class Chat:
        calls = 0
        def parse(self, **kwargs):
            self.calls += 1
            raise ValueError("malformed fixture")
    client = SimpleNamespace(chat=Chat())
    def search(q, limit):
        return [SearchHit(group_id="unit-source", rank=1, group=group())]
    r = run(query(), search, search, None, "owned", client, "unit-model")
    assert r.evidence and not r.claims and client.chat.calls == 1
    assert any("ANSWER_FAILED" in gap for gap in r.gaps)


def test_source_wording_inside_quote_is_not_a_completeness_claim():
    body = "- 10F: Equipment not raised to allow cleaning on all sides."
    quote = "Equipment not raised to allow cleaning on all sides."
    claims, gaps, status = validate_answer(model_answer(text=quote, excerpts=[dict(source_id="unit-source", quote=quote)]),
                                           query(), [group(body=body)])
    assert len(claims) == 1 and status == "partial"
    claims, _, _ = validate_answer(model_answer(text=f"All recorded violations: {quote}",
                                                excerpts=[dict(source_id="unit-source", quote=quote)]),
                                   query(), [group(body=body)])
    assert claims == []


def test_validator_feedback_allows_exactly_one_retry_and_records_lessons(tmp_path):
    bad = model_answer(excerpts=[dict(source_id="unit-source", quote="invented quote")])
    good = model_answer()

    class Chat:
        calls, messages = 0, []
        def parse(self, **kwargs):
            Chat.calls += 1
            Chat.messages.append(kwargs["messages"])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=bad if Chat.calls == 1 else good, content=None))])
    client = SimpleNamespace(chat=Chat())
    hit = SearchHit(group_id="unit-source", rank=1, score=1.0, group=group())
    ledger = tmp_path / "lessons.json"
    r = run(query(), lambda q, limit: [hit], lambda q, limit: [], None, "unit-index", client, "unit-model",
            {}, lessons_path=ledger)
    assert Chat.calls == 2 and r.counters["mistral_chat"] == 2
    assert len(r.claims) == 1 and [a["attempt"] for a in r.attempts] == [1, 2]
    assert r.attempts[0]["removed_reasons"] == ["QUOTE_MISSING"]
    assert "QUOTE_MISSING" in Chat.messages[1][-1]["content"]
    saved = json.loads(ledger.read_text())
    assert saved["reasons"]["QUOTE_MISSING"] == {"seen": 1, "fixed_by_retry": 1}
    # A second run starts with the code-written lesson in its system prompt; budget still caps at 2.
    Chat.calls, Chat.messages = 0, []
    r2 = run(query(), lambda q, limit: [hit], lambda q, limit: [], None, "unit-index", client, "unit-model",
             {}, lessons_path=ledger)
    assert any("character-for-character" in l for l in r2.lessons_applied)
    assert "Lessons from earlier validator rejections" in Chat.messages[0][0]["content"]
    assert r2.counters["mistral_chat"] <= 2


def test_no_retry_when_first_answer_passes():
    class Chat:
        calls = 0
        def parse(self, **kwargs):
            Chat.calls += 1
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=model_answer(), content=None))])
    hit = SearchHit(group_id="unit-source", rank=1, score=1.0, group=group())
    r = run(query(), lambda q, limit: [hit], lambda q, limit: [], None, "unit-index",
            SimpleNamespace(chat=Chat()), "unit-model", {})
    assert Chat.calls == 1 and len(r.attempts) == 1


def test_concurrent_ledger_updates_do_not_race(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from answer import update_ledger
    path = tmp_path / "lessons.json"
    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(lambda i: update_ledger(path, ["QUOTE_MISSING"] if i % 2 else [], None, False), range(40)))
    saved = json.loads(path.read_text())
    assert saved["runs"] == 40 and saved["runs_with_rejections"] == 20
    assert saved["reasons"]["QUOTE_MISSING"]["seen"] == 20
    assert not list(tmp_path.glob("*.tmp"))


def test_auto_scope_handles_none_dates_and_empty_date_catalog():
    groups = [
        {"camis": "41367337", "dba": "SUBWAY", "address": "1646 BRUCKNER BOULEVARD, Bronx 10473",
         "boro": "Bronx", "street": "BRUCKNER BOULEVARD", "zipcode": "10473", "inspection_date_key": None},
        {"camis": "41367337", "dba": "SUBWAY", "address": "1646 BRUCKNER BOULEVARD, Bronx 10473",
         "boro": "Bronx", "street": "BRUCKNER BOULEVARD", "zipcode": "10473", "inspection_date_key": "2026-10-05"},
    ]
    s = auto_scope("What did Subway in the Bronx get?", groups)
    assert s["mode"] == "entity" and s["camis"] == "41367337" and s["date"] == "2026-10-05"

    only_none = [groups[0]]
    s2 = auto_scope("What did Subway in the Bronx get on October 5?", only_none)
    assert s2["mode"] == "entity" and s2["camis"] == "41367337" and s2["date"] is None


def test_auto_scope_ignores_invalid_calendar_dates():
    groups = [
        {"camis": "41367337", "dba": "SUBWAY", "address": "1646 BRUCKNER BOULEVARD, Bronx 10473",
         "boro": "Bronx", "street": "BRUCKNER BOULEVARD", "zipcode": "10473", "inspection_date_key": "2026-10-05"},
    ]
    for q in [
        "What did Subway in the Bronx get on 2026-02-30?",
        "What did Subway in the Bronx get on May 99?",
        "What did Subway in the Bronx get on February 29?",
    ]:
        s = auto_scope(q, groups)
        assert s["date"] == "2026-10-05"
        assert make_query(q, s["camis"], s["date"]).inspection_date_key == "2026-10-05"

    leap = auto_scope("What did Subway in the Bronx get on February 29, 2024?", groups)
    assert leap["date"] == "2024-02-29"
    assert make_query("q", leap["camis"], leap["date"]).inspection_date_key == "2024-02-29"


def test_validate_answer_preserves_first_raw_row_failure_and_handles_null_fields():
    source = group(
        raw_row_ids=["row-1", "row-2"],
        raw_rows=[{"row_id": "row-1", "fields": {"camis": "00123456",
                   "inspection_date": "2026-01-01T00:00:00", "inspection_type": "unit-type"}}],
        score_values=["12", "20"],
    )
    claim = dict(text="Score 12: Recorded unit fixture description.", camis="00123456",
                 inspection_date_key="2026-01-01", inspection_type="unit-type",
                 source_ids=["unit-source"],
                 excerpts=[dict(source_id="unit-source", quote="Recorded unit fixture description.")])
    ans = ModelAnswer.model_validate(dict(
        claims=[claim], gaps=[], overall_status="partial",
        assessments=[dict(requirement_id=r, status="supported", source_ids=["unit-source"], reason="ok")
                     for r in query().requirements],
    ))
    claims, gaps, _ = validate_answer(ans, query(), [source])
    assert claims == []
    assert any("PROVENANCE_MISSING: removed claim:" in g for g in gaps)
    assert not any("GROUP_CONFLICT: removed claim:" in g for g in gaps)

    null_fields_source = group(raw_rows=[{"row_id": "unit-row", "fields": None}])
    claims2, gaps2, _ = validate_answer(model_answer(), query(), [null_fields_source])
    assert claims2 == []
    assert any("CLAIM_SCOPE_MISMATCH: removed claim:" in g for g in gaps2)


def test_validate_answer_rejects_out_of_scope_or_unprovenanced_assessments():
    bad_scope = group(group_id="wrong-camis", camis="99999999")
    ans = ModelAnswer.model_validate(dict(
        claims=[], gaps=[], overall_status="supported",
        assessments=[dict(requirement_id=r, status="supported", source_ids=["wrong-camis"], reason="bad")
                     for r in query().requirements],
    ))
    claims, gaps, status = validate_answer(ans, query(), [bad_scope])
    assert claims == [] and status == "insufficient"
    assert any("CLAIM_SCOPE_MISMATCH: assessment" in g for g in gaps)
    assert any("REQUIREMENT_UNKNOWN:" in g for g in gaps)


def test_retry_kept_when_equal_valid_claims_have_fewer_rejections(tmp_path):
    valid_claim = dict(text="Recorded unit fixture description.", camis="00123456",
                       inspection_date_key="2026-01-01", inspection_type="unit-type",
                       source_ids=["unit-source"],
                       excerpts=[dict(source_id="unit-source", quote="Recorded unit fixture description.")])
    invalid_claim = dict(text="Invented text.", camis="00123456",
                         inspection_date_key="2026-01-01", inspection_type="unit-type",
                         source_ids=["unit-source"],
                         excerpts=[dict(source_id="unit-source", quote="invented quote")])
    assessments = [dict(requirement_id=r, status="supported", source_ids=["unit-source"], reason="fixture")
                   for r in query().requirements]
    attempt1 = ModelAnswer.model_validate(dict(claims=[valid_claim, invalid_claim], gaps=[],
                                               overall_status="partial", assessments=assessments))
    attempt2 = ModelAnswer.model_validate(dict(claims=[valid_claim], gaps=[],
                                               overall_status="partial", assessments=assessments))

    class Chat:
        calls = 0

        def parse(self, **kwargs):
            Chat.calls += 1
            parsed = attempt1 if Chat.calls == 1 else attempt2
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed, content=None))])

    hit = SearchHit(group_id="unit-source", rank=1, score=1.0, group=group())
    ledger = tmp_path / "lessons.json"
    r = run(query(), lambda q, limit: [hit], lambda q, limit: [], None, "unit-index",
            SimpleNamespace(chat=Chat()), "unit-model", {}, lessons_path=ledger)
    assert len(r.claims) == 1
    assert not any("QUOTE_MISSING: removed claim:" in g for g in r.gaps)
    assert any("retry kept" in g for g in r.gaps)
    saved = json.loads(ledger.read_text())
    assert saved["retries_improved"] == 1
    assert saved["reasons"]["QUOTE_MISSING"] == {"seen": 1, "fixed_by_retry": 1}


def test_recovery_does_not_duplicate_existing_rejected_candidates():
    wrong = group(group_id="wrong-group", camis="99999999")
    hit = SearchHit(group_id="wrong-group", rank=1, score=1.0, group=wrong)

    class Elastic:
        def search(self, **kwargs):
            return {"hits": {"total": {"value": 1}, "hits": [{"_source": wrong.model_dump()}]}}

    r = run(query(), lambda q, limit: [hit], lambda q, limit: [], Elastic(), "owned")
    assert [c["group_id"] for c in r.candidates] == ["wrong-group"]


def test_make_query_validates_question_and_inspection_type():
    with pytest.raises(ValueError):
        make_query(None)
    with pytest.raises(ValueError):
        make_query("   ")
    with pytest.raises(ValueError):
        make_query("findings", "00123456", "2026-10-05", "")
    with pytest.raises(ValueError):
        make_query("findings", "00123456", "2026-10-05", " unit-type ")
    with pytest.raises(ValueError):
        make_query("findings", inspection_type="")
    with pytest.raises(ValueError):
        make_query("findings", "00123456", 20261005)
    with pytest.raises(ValueError):
        make_query("findings", borough="")
    with pytest.raises(ValueError):
        make_query("findings", borough="   ")
    with pytest.raises(ValueError):
        make_query("findings", borough=" Queens ")
    with pytest.raises(ValueError):
        make_query("findings", borough=123)


def test_resolve_subsumes_prefix_dba_unless_separately_named():
    from resolve import resolve
    groups = [
        {"camis": "41492331", "dba": "SANDRO'S LATIN FOOD", "address": "23-10 23 AVE",
         "boro": "Queens", "street": "23 AVENUE", "zipcode": "11105", "inspection_date_key": "2026-10-05"},
        {"camis": "50123175", "dba": "SANDRO'S", "address": "306 E 86 ST",
         "boro": "Manhattan", "street": "EAST 86 STREET", "zipcode": "10028", "inspection_date_key": "2026-10-05"},
        {"camis": "50123287", "dba": "STARBUCKS COFFEE #65494", "address": "100 E 53 ST",
         "boro": "Manhattan", "street": "2 AVENUE", "zipcode": "10022", "inspection_date_key": "2026-10-05"},
        {"camis": "41006744", "dba": "STARBUCKS", "address": "1500 8 AVE",
         "boro": "Manhattan", "street": "8 AVENUE", "zipcode": "10036", "inspection_date_key": "2026-10-05"},
        {"camis": "41367337", "dba": "SUBWAY", "address": "1646 BRUCKNER BLVD",
         "boro": "Bronx", "street": "BRUCKNER BOULEVARD", "zipcode": "10473", "inspection_date_key": "2026-10-05"},
        {"camis": "41456579", "dba": "SUBWAY", "address": "2000 CHURCH AVE",
         "boro": "Brooklyn", "street": "CHURCH AVENUE", "zipcode": "11226 ", "inspection_date_key": "2026-10-05"},
    ]
    r1 = resolve("What did inspectors find at Sandro's Latin Food?", groups)
    assert r1["status"] == "unique_name" and r1["camis"] == "41492331"

    r2 = resolve("What did inspectors find at Sandro's?", groups)
    assert r2["status"] == "unique_name" and r2["camis"] == "50123175"

    r3 = resolve("Compare Sandro's and Sandro's Latin Food", groups)
    assert r3["status"] == "ambiguous" and set(r3["candidates"]) == {"41492331", "50123175"}

    r4 = resolve("What did inspectors find at Starbucks Coffee #65494?", groups)
    assert r4["status"] == "unique_name" and r4["camis"] == "50123287"

    r5 = resolve("Subway 11226", groups)
    assert r5["status"] == "resolved_by_attributes" and r5["camis"] == "41456579"

    r6 = resolve("What violations were recorded at Subway?", groups)
    assert r6["status"] == "ambiguous" and set(r6["candidates"]) == {"41367337", "41456579"}


def test_validate_answer_rejects_assessment_with_bad_raw_rows():
    missing_raw = group(
        raw_row_ids=["row-1", "row-2"],
        raw_rows=[{"row_id": "row-1", "fields": {"camis": "00123456",
                   "inspection_date": "2026-01-01T00:00:00", "inspection_type": "unit-type"}}],
    )
    ans = ModelAnswer.model_validate(dict(
        claims=[], gaps=[], overall_status="supported",
        assessments=[dict(requirement_id=r, status="supported", source_ids=["unit-source"], reason="ok")
                     for r in query().requirements],
    ))
    _, gaps, status = validate_answer(ans, query(), [missing_raw])
    assert status == "insufficient"
    assert any("PROVENANCE_MISSING: assessment" in g for g in gaps)
    assert any("REQUIREMENT_UNKNOWN:" in g for g in gaps)

    mismatched_raw = group(
        raw_rows=[{"row_id": "unit-row", "fields": {"camis": "99999999",
                   "inspection_date": "2026-01-01T00:00:00", "inspection_type": "unit-type"}}],
    )
    _, gaps2, status2 = validate_answer(ans, query(), [mismatched_raw])
    assert status2 == "insufficient"
    assert any("CLAIM_SCOPE_MISMATCH: assessment" in g for g in gaps2)
    assert any("REQUIREMENT_UNKNOWN:" in g for g in gaps2)


def test_ledger_handles_non_dict_json_and_missing_parent(tmp_path):
    from answer import load_ledger, lessons_from, update_ledger

    bad_list = tmp_path / "list.json"
    bad_list.write_text("[]")
    loaded = load_ledger(bad_list)
    assert loaded == {"runs": 0, "runs_with_rejections": 0, "retries": 0, "retries_improved": 0, "reasons": {}}
    assert lessons_from(loaded) == []

    nested = tmp_path / "nested" / "dir" / "lessons.json"
    bad_partial = tmp_path / "partial.json"
    bad_partial.write_text('{"runs": true, "reasons": "bad"}')
    updated_partial = update_ledger(bad_partial, ["QUOTE_MISSING"], [], False)
    assert updated_partial["runs"] == 1 and updated_partial["reasons"]["QUOTE_MISSING"]["seen"] == 1

    updated_nested = update_ledger(nested, ["QUOTE_MISSING"], [], True)
    assert nested.exists() and updated_nested["retries_improved"] == 1


def test_assess_and_answer_handles_none_violations():
    from answer import assess_and_answer

    class Chat:
        def parse(self, **kwargs):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=model_answer(), content=None))])

    counters = dict(mistral_chat=0)
    ans, claims, _, _ = assess_and_answer(
        SimpleNamespace(chat=Chat()), "unit-model", query(), [group(violations=None)], {}, counters
    )
    assert len(ans.claims) == 1 and len(claims) == 1 and counters["mistral_chat"] == 1


def test_retry_failure_and_budget_skip_recorded_in_gaps(tmp_path, monkeypatch):
    bad = model_answer(excerpts=[dict(source_id="unit-source", quote="invented quote")])

    class FailingRetryChat:
        calls = 0

        def parse(self, **kwargs):
            FailingRetryChat.calls += 1
            if FailingRetryChat.calls == 1:
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=bad, content=None))])
            raise TimeoutError("retry timeout")

    hit = SearchHit(group_id="unit-source", rank=1, score=1.0, group=group())
    ledger = tmp_path / "lessons.json"
    r = run(query(), lambda q, limit: [hit], lambda q, limit: [], None, "unit-index",
            SimpleNamespace(chat=FailingRetryChat()), "unit-model", {}, lessons_path=ledger)
    assert FailingRetryChat.calls == 2
    assert r.attempts[1] == {"attempt": 2, "error": "TimeoutError"}
    assert any("RETRY_FAILED: TimeoutError" in g for g in r.gaps)
    saved = json.loads(ledger.read_text())
    assert saved["retries"] == 1 and saved["retries_improved"] == 0

    import demo as demo_mod
    now = [0.0]
    monkeypatch.setattr(demo_mod.time, "monotonic", lambda: now[0])

    class ExhaustingFirstChat:
        calls = 0

        def parse(self, **kwargs):
            ExhaustingFirstChat.calls += 1
            now[0] = 61.0
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=bad, content=None))])

    r_timeout = run(query(), lambda q, limit: [hit], lambda q, limit: [], None, "unit-index",
                    SimpleNamespace(chat=ExhaustingFirstChat()), "unit-model", {}, deadline_seconds=60)
    assert ExhaustingFirstChat.calls == 1
    assert any("TIME_BUDGET: self-correction retry skipped" in g for g in r_timeout.gaps)


def test_raw_rows_checks_duplicate_ids_malformed_shapes_and_date_boundary():
    dup_id_mismatch = group(raw_rows=[
        {"row_id": "unit-row", "fields": {"camis": "99999999",
         "inspection_date": "2026-01-01T00:00:00", "inspection_type": "unit-type"}},
        {"row_id": "unit-row", "fields": {"camis": "00123456",
         "inspection_date": "2026-01-01T00:00:00", "inspection_type": "unit-type"}},
    ])
    claims, gaps, _ = validate_answer(model_answer(), query(), [dup_id_mismatch])
    assert claims == [] and any("CLAIM_SCOPE_MISMATCH: removed claim:" in g for g in gaps)

    bad_fields = group(raw_rows=[{"row_id": "unit-row", "fields": "not-a-dict"}])
    claims2, gaps2, _ = validate_answer(model_answer(), query(), [bad_fields])
    assert claims2 == [] and any("CLAIM_SCOPE_MISMATCH: removed claim:" in g for g in gaps2)

    bad_row = group(raw_rows=["not-a-dict"])
    claims3, gaps3, _ = validate_answer(model_answer(), query(), [bad_row])
    assert claims3 == [] and any("PROVENANCE_MISSING: removed claim:" in g for g in gaps3)

    bad_date_suffix = group(raw_rows=[
        {"row_id": "unit-row", "fields": {"camis": "00123456",
         "inspection_date": "2026-01-01-extra", "inspection_type": "unit-type"}},
    ])
    claims4, gaps4, _ = validate_answer(model_answer(), query(), [bad_date_suffix])
    assert claims4 == [] and any("CLAIM_SCOPE_MISMATCH: removed claim:" in g for g in gaps4)

    space_date = group(raw_rows=[
        {"row_id": "unit-row", "fields": {"camis": "00123456",
         "inspection_date": "2026-01-01 12:30:00", "inspection_type": "unit-type"}},
    ])
    claims5, _, status5 = validate_answer(model_answer(), query(), [space_date])
    assert len(claims5) == 1 and status5 == "partial"


def test_ledger_sanitizes_malformed_reason_entries(tmp_path):
    from answer import load_ledger, update_ledger

    corrupt = tmp_path / "lessons.json"
    corrupt.write_text(json.dumps({
        "runs": 2,
        "runs_with_rejections": 1,
        "retries": 0,
        "retries_improved": 0,
        "reasons": {
            "QUOTE_MISSING": {"seen": True, "fixed_by_retry": "bad"},
            "CITATION_UNKNOWN": "not-a-dict",
            "PROVENANCE_MISSING": {"seen": 3},
        },
    }))
    loaded = load_ledger(corrupt)
    assert loaded["reasons"] == {
        "QUOTE_MISSING": {"seen": 0, "fixed_by_retry": 0},
        "PROVENANCE_MISSING": {"seen": 3, "fixed_by_retry": 0},
    }
    updated = update_ledger(corrupt, ["QUOTE_MISSING", "CITATION_UNKNOWN"], [], True)
    assert updated["runs"] == 3
    assert updated["reasons"]["QUOTE_MISSING"] == {"seen": 1, "fixed_by_retry": 1}
    assert updated["reasons"]["CITATION_UNKNOWN"] == {"seen": 1, "fixed_by_retry": 1}


def test_fuse_rejects_conflicting_metadata_for_same_group_id():
    a = group(group_id="same-id", camis="00123456")
    b = group(group_id="same-id", camis="00123457")
    lexical = [SearchHit(group_id="same-id", rank=1, score=1.0, group=a)]
    semantic = [SearchHit(group_id="same-id", rank=1, score=0.9, group=b)]
    with pytest.raises(ValueError, match="Conflicting metadata"):
        fuse(query(), lexical, semantic)


def test_recovery_rejects_mismatched_document_id_and_missing_date():
    from contracts import QuerySpec

    class MismatchedElastic:
        def search(self, **kwargs):
            return {"hits": {"total": {"value": 1}, "hits": [{"_id": "other-id", "_source": group().model_dump()}]}}

    counters = dict(recovery_rounds=0, recovery_logical=0, elastic_logical=0)
    rows, gaps, total = recover(MismatchedElastic(), "owned", query(), counters)
    assert rows == [] and total is None and "LOOKUP_FAILED" in gaps[0] and "ValueError" in gaps[0]

    bad_counters = dict(recovery_rounds=0, recovery_logical=0, elastic_logical=0)
    no_date_query = QuerySpec(question="q", camis="00123456")
    with pytest.raises(ValueError, match="inspection_date_key"):
        recover(MismatchedElastic(), "owned", no_date_query, bad_counters)
    assert bad_counters["recovery_rounds"] == 0


def test_resolve_does_not_disambiguate_using_tokens_from_dba_name():
    from resolve import resolve

    groups = [
        {"camis": "11111111", "dba": "BROOKLYN BAGEL", "address": "100 FLATBUSH AVE",
         "boro": "Brooklyn", "street": "FLATBUSH AVENUE", "zipcode": "11217", "inspection_date_key": "2026-10-05"},
        {"camis": "22222222", "dba": "BROOKLYN BAGEL", "address": "200 BROADWAY",
         "boro": "Manhattan", "street": "BROADWAY", "zipcode": "10012", "inspection_date_key": "2026-10-05"},
        {"camis": "33333333", "dba": "CHURCH STREET CAFE", "address": "10 CHURCH ST",
         "boro": "Manhattan", "street": "CHURCH STREET", "zipcode": "10007", "inspection_date_key": "2026-10-05"},
        {"camis": "44444444", "dba": "CHURCH STREET CAFE", "address": "20 FULTON ST",
         "boro": "Manhattan", "street": "FULTON STREET", "zipcode": "10038", "inspection_date_key": "2026-10-05"},
    ]
    r_name_only = resolve("What violations were recorded at Brooklyn Bagel?", groups)
    assert r_name_only["status"] == "ambiguous" and r_name_only["camis"] is None

    r_explicit_boro = resolve("What violations were recorded at Brooklyn Bagel in Brooklyn?", groups)
    assert r_explicit_boro["status"] == "resolved_by_attributes" and r_explicit_boro["camis"] == "11111111"

    r_other_boro = resolve("What violations were recorded at Brooklyn Bagel in Manhattan?", groups)
    assert r_other_boro["status"] == "resolved_by_attributes" and r_other_boro["camis"] == "22222222"

    r_street_in_dba = resolve("What violations were recorded at Church Street Cafe?", groups)
    assert r_street_in_dba["status"] == "ambiguous" and r_street_in_dba["camis"] is None

    r_explicit_street = resolve("Church Street Cafe on Church Street", groups)
    assert r_explicit_street["status"] == "resolved_by_attributes" and r_explicit_street["camis"] == "33333333"


def test_auto_scope_ignores_malformed_inspection_date_keys():
    groups = [
        {"camis": "41367337", "dba": "SUBWAY", "address": "1646 BRUCKNER BLVD",
         "boro": "Bronx", "street": "BRUCKNER BOULEVARD", "zipcode": "10473", "inspection_date_key": "nodate"},
        {"camis": "41367337", "dba": "SUBWAY", "address": "1646 BRUCKNER BLVD",
         "boro": "Bronx", "street": "BRUCKNER BOULEVARD", "zipcode": "10473", "inspection_date_key": "2026-1-5"},
        {"camis": "41367337", "dba": "SUBWAY", "address": "1646 BRUCKNER BLVD",
         "boro": "Bronx", "street": "BRUCKNER BOULEVARD", "zipcode": "10473", "inspection_date_key": "2026-10-05"},
    ]
    s_latest = auto_scope("What did Subway in the Bronx get?", groups)
    assert s_latest["mode"] == "entity" and s_latest["date"] == "2026-10-05"

    s_absent = auto_scope("What did Subway in the Bronx get on October 9?", groups)
    assert s_absent["mode"] == "entity" and s_absent["date"] == "2026-10-09"

    only_bad = groups[:2]
    s_only_bad = auto_scope("What did Subway in the Bronx get on October 9?", only_bad)
    assert s_only_bad["mode"] == "entity" and s_only_bad["date"] is None


def test_completeness_check_blocks_short_quote_and_repeat_bypass():
    body = "- 10F: Equipment not raised to allow cleaning on all sides."
    bypass = model_answer(
        text="The restaurant fixed all violations and passed all checks.",
        excerpts=[dict(source_id="unit-source", quote="all")],
    )
    claims, gaps, status = validate_answer(bypass, query(), [group(body=body)])
    assert claims == [] and status == "insufficient"
    assert any("COMPLETENESS_UNPROVEN: removed claim:" in g for g in gaps)

    punct_bypass = model_answer(
        text="The restaurant passed only this check.",
        excerpts=[dict(source_id="unit-source", quote="only.")],
    )
    claims_p, gaps_p, _ = validate_answer(
        punct_bypass, query(), [group(body="One violation only.")]
    )
    assert claims_p == []
    assert any("COMPLETENESS_UNPROVEN: removed claim:" in g for g in gaps_p)


def test_raw_rows_rejects_unhashable_or_empty_row_id():
    for bad_row_id in (["list-id"], {"dict": "id"}, "", None, 123):
        source = group(raw_rows=[{"row_id": bad_row_id, "fields": {"camis": "00123456",
                       "inspection_date": "2026-01-01T00:00:00", "inspection_type": "unit-type"}}])
        claims, gaps, status = validate_answer(model_answer(), query(), [source])
        assert claims == [] and status == "insufficient"
        assert any("PROVENANCE_MISSING: removed claim:" in g for g in gaps)


def test_scalar_conflict_checks_container_type_and_inflections():
    conflicting = group(score_values=["12", "20"])
    for text in ("Scored 12: Recorded unit fixture description.",
                 "Graded A: Recorded unit fixture description.",
                 "Scores recorded: Recorded unit fixture description."):
        ans = model_answer(text=text)
        target = conflicting if "Scor" in text else group(grade_values=["A", "B"])
        claims, gaps, _ = validate_answer(ans, query(), [target])
        assert claims == []
        assert any("GROUP_CONFLICT: removed claim:" in g for g in gaps)

    non_list = group(grade_values="AB", score_values=12)
    claims_ok, _, status_ok = validate_answer(model_answer(text="Score 12: Recorded unit fixture description."),
                                              query(), [non_list])
    assert len(claims_ok) == 1 and status_ok == "partial"


def test_fuse_checks_boro_provenance_body_and_positive_k():
    base = group(group_id="same-id", boro="Queens")
    lexical = [SearchHit(group_id="same-id", rank=1, score=1.0, group=base)]

    for updates in (
        {"boro": "Manhattan"},
        {"raw_row_ids": ["other-row"]},
        {"body": "Tampered body text."},
    ):
        semantic = [SearchHit(group_id="same-id", rank=1, score=0.9,
                              group=group(**({"group_id": "same-id", "boro": "Queens"} | updates)))]
        with pytest.raises(ValueError, match="Conflicting metadata"):
            fuse(query(), lexical, semantic)

    for bad_k in (0, -1, False):
        with pytest.raises(ValueError, match="positive"):
            fuse(query(), lexical, [], k=bad_k)


def test_mask_spans_does_not_join_words_across_removed_dba():
    from resolve import resolve

    groups = [
        {"camis": "11111111", "dba": "CAFE", "address": "10 MAIN ST",
         "boro": "Staten Island", "street": "MAIN STREET", "zipcode": "10301", "inspection_date_key": "2026-10-05"},
        {"camis": "22222222", "dba": "CAFE", "address": "20 FLATBUSH AVE",
         "boro": "Brooklyn", "street": "FLATBUSH AVENUE", "zipcode": "11226", "inspection_date_key": "2026-10-05"},
    ]
    r_split = resolve("Staten Cafe Island", groups)
    assert r_split["status"] == "ambiguous" and r_split["camis"] is None

    r_real = resolve("Cafe in Staten Island", groups)
    assert r_real["status"] == "resolved_by_attributes" and r_real["camis"] == "11111111"

    r_overlap = resolve("Compare Cafe in Brooklyn and Staten Island", groups)
    assert r_overlap["status"] == "ambiguous" and r_overlap["camis"] is None


def test_auto_scope_does_not_pick_arbitrary_borough_when_multiple_named():
    groups = [
        {"camis": "41367337", "dba": "SUBWAY", "address": "1646 BRUCKNER BLVD",
         "boro": "Bronx", "street": "BRUCKNER BOULEVARD", "zipcode": "10473", "inspection_date_key": "2026-10-05"},
    ]
    s_multi = auto_scope("Compare mice violations in Queens and Brooklyn", groups)
    assert s_multi["mode"] == "conceptual" and s_multi["borough"] is None
    assert any("multiple boroughs" in step for step in s_multi["steps"])

    s_single = auto_scope("Which Queens restaurants had mice?", groups)
    assert s_single["mode"] == "conceptual" and s_single["borough"] == "Queens"


def test_validate_answer_rejects_blank_row_ids_and_punctuation_only_quotes():
    for bad_ids in ([""], ["   "], ["unit-row", "  "]):
        source = group(raw_row_ids=bad_ids)
        claims, gaps, status = validate_answer(model_answer(), query(), [source])
        assert claims == [] and status == "insufficient"
        assert any("PROVENANCE_MISSING: assessment" in g for g in gaps)
        assert any("PROVENANCE_MISSING: removed claim:" in g for g in gaps)

    ws_raw_row = group(raw_row_ids=["   "], raw_rows=[
        {"row_id": "   ", "fields": {"camis": "00123456",
         "inspection_date": "2026-01-01T00:00:00", "inspection_type": "unit-type"}},
    ])
    claims_ws, gaps_ws, _ = validate_answer(model_answer(), query(), [ws_raw_row])
    assert claims_ws == [] and any("PROVENANCE_MISSING: removed claim:" in g for g in gaps_ws)

    extra_ws_raw_row = group(raw_rows=[
        {"row_id": "unit-row", "fields": {"camis": "00123456",
         "inspection_date": "2026-01-01T00:00:00", "inspection_type": "unit-type"}},
        {"row_id": "   ", "fields": {"camis": "00123456",
         "inspection_date": "2026-01-01T00:00:00", "inspection_type": "unit-type"}},
    ])
    claims_extra, gaps_extra, _ = validate_answer(model_answer(), query(), [extra_ws_raw_row])
    assert claims_extra == [] and any("PROVENANCE_MISSING: removed claim:" in g for g in gaps_extra)

    for punct in (".", "...", "-", "   "):
        ans = model_answer(excerpts=[dict(source_id="unit-source", quote=punct)])
        claims_p, gaps_p, status_p = validate_answer(ans, query(), [group(body="Finding - recorded... ok.")])
        assert claims_p == [] and status_p == "insufficient"
        assert any("QUOTE_MISSING: removed claim:" in g for g in gaps_p)


def test_fuse_checks_scalar_conflict_and_raw_rows_and_non_finite_k():
    base = group(group_id="same-id", score_values=["12"], grade_values=["A"], conflicts=[],
                 raw_rows=[{"row_id": "unit-row", "fields": {"camis": "00123456",
                            "inspection_date": "2026-01-01T00:00:00", "inspection_type": "unit-type"}}])
    lexical = [SearchHit(group_id="same-id", rank=1, score=1.0, group=base)]

    for updates in (
        {"score_values": ["12", "20"]},
        {"grade_values": ["A", "B"]},
        {"conflicts": ["score"]},
        {"raw_rows": [{"row_id": "unit-row", "fields": {"camis": "99999999",
                       "inspection_date": "2026-01-01T00:00:00", "inspection_type": "unit-type"}}]},
        {"raw_rows": None},
    ):
        semantic = [SearchHit(group_id="same-id", rank=1, score=0.9, group=base.model_copy(update=updates))]
        with pytest.raises(ValueError, match="Conflicting metadata"):
            fuse(query(), lexical, semantic)

    for bad_k in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="finite positive"):
            fuse(query(), lexical, [], k=bad_k)


def test_select_bundle_rejects_negative_or_bool_caps():
    candidates = [dict(accepted=True, group=group())]
    for bad_groups in (-1, True):
        with pytest.raises(ValueError, match="max_groups"):
            select_bundle(candidates, max_groups=bad_groups)
    for bad_chars in (-1, False):
        with pytest.raises(ValueError, match="max_chars"):
            select_bundle(candidates, max_chars=bad_chars)
    assert select_bundle(candidates, max_groups=0)[0] == []
    assert select_bundle(candidates, max_chars=0)[0] == []


def test_auto_scope_preserves_date_appearance_order_and_handles_int_zipcode():
    from resolve import resolve

    groups = [
        {"camis": "41367337", "dba": "SUBWAY", "address": "1646 BRUCKNER BLVD",
         "boro": "Bronx", "street": "BRUCKNER BOULEVARD", "zipcode": 10473, "inspection_date_key": "2026-10-05"},
        {"camis": "41367337", "dba": "SUBWAY", "address": "1646 BRUCKNER BLVD",
         "boro": "Bronx", "street": "BRUCKNER BOULEVARD", "zipcode": 10473, "inspection_date_key": "2024-03-08"},
        {"camis": "41456579", "dba": "SUBWAY", "address": "2000 CHURCH AVE",
         "boro": "Brooklyn", "street": "CHURCH AVENUE", "zipcode": 11226, "inspection_date_key": "2026-10-05"},
    ]
    r_int_zip = resolve("Subway 10473", groups)
    assert r_int_zip["status"] == "resolved_by_attributes" and r_int_zip["camis"] == "41367337"

    s_month_first = auto_scope(
        "What did Subway in the Bronx get on March 8, 2024 compared to 2026-10-05?", groups
    )
    assert s_month_first["mode"] == "entity" and s_month_first["date"] == "2024-03-08"

    s_iso_first = auto_scope(
        "What did Subway in the Bronx get on 2024-03-08 compared to October 5, 2026?", groups
    )
    assert s_iso_first["mode"] == "entity" and s_iso_first["date"] == "2024-03-08"

    s_invalid_then_valid = auto_scope(
        "What did Subway in the Bronx get on 2026-02-30 or March 8, 2024?", groups
    )
    assert s_invalid_then_valid["mode"] == "entity" and s_invalid_then_valid["date"] == "2024-03-08"


def test_fuse_checks_same_branch_conflicts_and_validates_weights():
    a = group(group_id="same-id", camis="00123456")
    b = group(group_id="same-id", camis="00123457")
    dup_conflict = [
        SearchHit(group_id="same-id", rank=1, score=1.0, group=a),
        SearchHit(group_id="same-id", rank=2, score=0.5, group=b),
    ]
    with pytest.raises(ValueError, match="Conflicting metadata"):
        fuse(query(), dup_conflict, [])

    dup_identical = [
        SearchHit(group_id="same-id", rank=1, score=1.0, group=a),
        SearchHit(group_id="same-id", rank=2, score=0.5, group=a),
    ]
    rows = fuse(query(), dup_identical, [])
    assert len(rows) == 1 and rows[0]["lexical_rank"] == 1
    assert rows[0]["fused_score"] == query().lexical_weight / 61

    for bad_weight in (-0.1, float("nan"), float("inf"), True):
        bad_q = query().model_copy(update={"lexical_weight": bad_weight})
        with pytest.raises(ValueError, match="weight"):
            fuse(bad_q, [], [])


def test_recovery_rejects_inconsistent_totals_and_demo_deduplicates_recovery_rows():
    class BadTotalElastic:
        def __init__(self, total, hits):
            self._total = total
            self._hits = hits

        def search(self, **kwargs):
            return {"hits": {"total": self._total, "hits": self._hits}}

    one_hit = [{"_id": "unit-source", "_source": group().model_dump()}]
    for bad_total in (False, -1, "1", {"value": 0}):
        counters = dict(recovery_rounds=0, recovery_logical=0, elastic_logical=0)
        rows, gaps, total = recover(BadTotalElastic(bad_total, one_hit), "owned", query(), counters)
        assert rows == [] and total is None and "LOOKUP_FAILED" in gaps[0]

    class DupRecoveryElastic:
        def search(self, **kwargs):
            return {"hits": {"total": {"value": 2}, "hits": one_hit * 2}}

    r = run(query(), lambda q, limit: [], lambda q, limit: [], DupRecoveryElastic(), "owned")
    assert [c["group_id"] for c in r.candidates] == ["unit-source"]


def test_scalar_conflict_via_conflicts_field_gerunds_and_nonneg_ledger(tmp_path):
    from answer import load_ledger, update_ledger

    for text, conflict_field in (
        ("Scoring 12: Recorded unit fixture description.", "score"),
        ("Grading A: Recorded unit fixture description.", "grade"),
    ):
        ans = model_answer(text=text)
        source = group(conflicts=[conflict_field])
        claims, gaps, status = validate_answer(ans, query(), [source])
        assert claims == [] and status == "insufficient"
        assert any("GROUP_CONFLICT: removed claim:" in g for g in gaps)

    bad_ledger = tmp_path / "lessons.json"
    bad_ledger.write_text(json.dumps({
        "runs": -3,
        "runs_with_rejections": -1,
        "retries": -2,
        "retries_improved": -1,
        "reasons": {"QUOTE_MISSING": {"seen": -4, "fixed_by_retry": -2}},
    }))
    loaded = load_ledger(bad_ledger)
    assert loaded == {
        "runs": 0,
        "runs_with_rejections": 0,
        "retries": 0,
        "retries_improved": 0,
        "reasons": {"QUOTE_MISSING": {"seen": 0, "fixed_by_retry": 0}},
    }
    updated = update_ledger(bad_ledger, ["QUOTE_MISSING"], [], True)
    assert updated["runs"] == 1
    assert updated["reasons"]["QUOTE_MISSING"] == {"seen": 1, "fixed_by_retry": 1}
