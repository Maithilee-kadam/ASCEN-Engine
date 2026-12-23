import io
import zipfile
from unittest.mock import AsyncMock, patch
from app.integrations.base import ProviderChatResponse
from app.services.data_analysis_service import data_analysis_service, parse_xlsx_bytes
from tests.conftest import register_and_login


def _make_minimal_xlsx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<si><t>Product</t></si><si><t>Revenue</t></si>"
            "<si><t>Widget</t></si><si><t>Gadget</t></si></sst>",
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
            '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>150</v></c></row>'
            '<row r="3"><c r="A3" t="s"><v>3</v></c><c r="B3"><v>250</v></c></row>'
            "</sheetData></worksheet>",
        )
    return buf.getvalue()


def test_xlsx_safe_parser_and_dataset_full_workflow(client):
    cols, rows = parse_xlsx_bytes(_make_minimal_xlsx())
    assert cols == ["Product", "Revenue"]
    assert len(rows) == 2 and rows[1]["Revenue"] == 250.0

    alice_headers, _ = register_and_login(client, "data_alice@example.com", "Alice")
    bob_headers, _ = register_and_login(client, "data_bob@example.com", "Bob")

    csv_bytes = (
        b"region,sales,notes\n"
        b"East,100, ok \n"
        b"West,200,good\n"
        b"East,100, ok \n"
        b"North,,missing\n"
    )
    up_csv = client.post(
        "/api/v1/files/upload",
        files={"file": ("sales_a.csv", csv_bytes, "text/csv")},
        headers=alice_headers,
    )
    assert up_csv.status_code == 201, up_csv.text
    id_a = up_csv.json()["id"]

    up_json = client.post(
        "/api/v1/files/upload",
        files={"file": ("sales_b.json", b'[{"region":"East","sales":300},{"region":"South","sales":150}]', "application/json")},
        headers=alice_headers,
    )
    assert up_json.status_code == 201, up_json.text
    id_b = up_json.json()["id"]

    up_xlsx = client.post(
        "/api/v1/files/upload",
        files={"file": ("sheet.xlsx", _make_minimal_xlsx(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers=alice_headers,
    )
    assert up_xlsx.status_code == 201, up_xlsx.text
    id_x = up_xlsx.json()["id"]

    # List & profile
    ds_list = client.get("/api/v1/data/datasets", headers=alice_headers)
    assert ds_list.status_code == 200 and len(ds_list.json()["datasets"]) == 3

    prof = client.post(f"/api/v1/data/{id_a}/profile", headers=alice_headers)
    assert prof.status_code == 200, prof.text
    p_body = prof.json()
    assert p_body["row_count"] == 4
    assert p_body["duplicate_rows"] == 1
    assert p_body["cleaning_suggestions"]

    # XLSX profile works without openpyxl/pandas
    x_prof = client.post(f"/api/v1/data/{id_x}/profile", headers=alice_headers)
    assert x_prof.status_code == 200 and x_prof.json()["row_count"] == 2

    # Query: filter + group/aggregate
    q = client.post(
        f"/api/v1/data/{id_a}/query",
        json={"group_by": "region", "agg_column": "sales", "agg_func": "sum", "sort_by": "sum_sales", "sort_desc": True},
        headers=alice_headers,
    )
    assert q.status_code == 200, q.text
    assert q.json()["grouped"] is True

    # Non-destructive cleaning preview
    clean = client.post(
        f"/api/v1/data/{id_a}/clean",
        json={"operations": ["trim_whitespace", "fill_missing", "drop_duplicates"], "fill_value": "0"},
        headers=alice_headers,
    )
    assert clean.status_code == 200, clean.text
    assert clean.json()["non_destructive"] is True
    assert clean.json()["rows_before"] == 4 and clean.json()["rows_after"] == 3

    # Chart series (bar + histogram)
    ch = client.post(
        f"/api/v1/data/{id_a}/chart",
        json={"chart_type": "bar", "x_column": "region", "y_column": "sales"},
        headers=alice_headers,
    )
    assert ch.status_code == 200 and ch.json()["series"]

    hist = client.post(
        f"/api/v1/data/{id_a}/chart",
        json={"chart_type": "histogram", "x_column": "sales", "bins": 4},
        headers=alice_headers,
    )
    assert hist.status_code == 200 and len(hist.json()["series"]) == 4

    # Compare two datasets
    cmp_res = client.post(
        "/api/v1/data/compare",
        json={"file_id_a": id_a, "file_id_b": id_b},
        headers=alice_headers,
    )
    assert cmp_res.status_code == 200, cmp_res.text
    assert "sales" in cmp_res.json()["common_columns"]
    assert cmp_res.json()["numeric_mean_deltas"]

    # Natural-language dataset Q&A with untrusted boundary tag
    mock_chat = AsyncMock(
        return_value=ProviderChatResponse(content="Total East sales is 200.", provider="gemini", model_id="mock", tokens_in=10, tokens_out=8)
    )
    with patch.object(data_analysis_service.router, "route_chat", mock_chat):
        ask = client.post(
            f"/api/v1/data/{id_a}/ask",
            json={"question": "What are total East sales?"},
            headers=alice_headers,
        )
        assert ask.status_code == 200 and "200" in ask.json()["answer"]
        assert any("<UNTRUSTED_DATASET" in m.content for m in mock_chat.call_args.kwargs["messages"])

    # Cross-user isolation
    assert client.post(f"/api/v1/data/{id_a}/profile", headers=bob_headers).status_code == 404
    assert client.post(
        "/api/v1/data/compare",
        json={"file_id_a": id_a, "file_id_b": id_b},
        headers=bob_headers,
    ).status_code == 404


def test_task_planning_sensitive_approval_and_resume_limits(client):
    alice_headers, _ = register_and_login(client, "task_alice@example.com", "Alice")
    bob_headers, _ = register_and_login(client, "task_bob@example.com", "Bob")

    plan = client.post(
        "/api/v1/tasks/plan",
        json={
            "title": "Analyze and clean data",
            "steps": [
                {"key": "s1", "title": "Inspect CSV schema", "task_type": "chat"},
                {"key": "s2", "title": "Delete obsolete backup file", "depends_on": ["s1"], "task_type": "chat"},
            ],
        },
        headers=alice_headers,
    )
    assert plan.status_code == 201, plan.text
    p_data = plan.json()
    parent_id = p_data["id"]
    subtasks = p_data["subtasks"]
    assert len(subtasks) == 2
    # Sensitive step auto-flagged for approval!
    assert subtasks[1]["requires_approval"] is True
    assert subtasks[0]["requires_approval"] is False

    # Cross-user isolation
    assert client.get(f"/api/v1/tasks/{parent_id}", headers=bob_headers).status_code == 404
    assert client.post(f"/api/v1/tasks/{parent_id}/resume", headers=bob_headers).status_code == 404

    # Resuming while a sensitive subtask lacks approval is blocked with HTTP 409 Conflict!
    blocked = client.post(f"/api/v1/tasks/{parent_id}/resume", headers=alice_headers)
    assert blocked.status_code == 409


def test_m3_xlsx_parser_hardening_rejects_malformed_and_oversized_archives():
    import pytest
    from app.core.exceptions import ValidationError
    from app.services import data_analysis_service as das_mod

    # 1. Malformed archive
    with pytest.raises(ValidationError):
        parse_xlsx_bytes(b"PK\x03\x04NOT_A_REAL_ZIP")

    # 2. Malformed XML inside sheet1.xml
    bad_xml = io.BytesIO()
    with zipfile.ZipFile(bad_xml, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", "<worksheet><unclosed>")
    with pytest.raises(ValidationError):
        parse_xlsx_bytes(bad_xml.getvalue())

    # 3. Invalid cell reference
    bad_ref = io.BytesIO()
    with zipfile.ZipFile(bad_ref, "w") as zf:
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1"><c r="BAD!!REF"><v>1</v></c></row></sheetData></worksheet>',
        )
    with pytest.raises(ValidationError):
        parse_xlsx_bytes(bad_ref.getvalue())

    # 4. Invalid shared-string integer index
    bad_idx = io.BytesIO()
    with zipfile.ZipFile(bad_idx, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>')
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1"><c r="A1" t="s"><v>not_an_int</v></c></row></sheetData></worksheet>',
        )
    with pytest.raises(ValidationError):
        parse_xlsx_bytes(bad_idx.getvalue())

    # 5. Actual decompressed-byte limit enforced even when archive compresses down small
    big_xml = (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + ("<!--padding-->" * 15000)
        + "</worksheet>"
    )
    big_buf = io.BytesIO()
    with zipfile.ZipFile(big_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", big_xml)
    with patch.object(das_mod, "MAX_XLSX_PART_BYTES", 2048):
        with pytest.raises(ValidationError):
            parse_xlsx_bytes(big_buf.getvalue())


def test_m4_dag_validation_and_sensitive_keyword_detection(client):
    headers, _ = register_and_login(client, "dag_val@example.com", "DAG Val")

    # 1. Duplicate keys rejected
    assert client.post(
        "/api/v1/tasks/plan",
        json={"title": "Dup", "steps": [{"key": "a", "title": "One"}, {"key": "a", "title": "Two"}]},
        headers=headers,
    ).status_code == 400

    # 2. Unknown dependency rejected
    assert client.post(
        "/api/v1/tasks/plan",
        json={"title": "Unknown", "steps": [{"key": "a", "title": "One", "depends_on": ["missing"]}]},
        headers=headers,
    ).status_code == 400

    # 3. Self dependency rejected
    assert client.post(
        "/api/v1/tasks/plan",
        json={"title": "Self", "steps": [{"key": "a", "title": "One", "depends_on": ["a"]}]},
        headers=headers,
    ).status_code == 400

    # 4. Cycle rejected
    assert client.post(
        "/api/v1/tasks/plan",
        json={
            "title": "Cycle",
            "steps": [
                {"key": "a", "title": "Step A", "depends_on": ["b"]},
                {"key": "b", "title": "Step B", "depends_on": ["a"]},
            ],
        },
        headers=headers,
    ).status_code == 400

    # 5. Valid forward dependency succeeds & sensitive phrases trigger requires_approval
    ok = client.post(
        "/api/v1/tasks/plan",
        json={
            "title": "Forward DAG",
            "steps": [
                {"key": "second", "title": "Erase old cache and unlink temp", "depends_on": ["first"]},
                {"key": "first", "title": "Clear directory staging check"},
            ],
        },
        headers=headers,
    )
    assert ok.status_code == 201, ok.text
    subs = ok.json()["subtasks"]
    assert len(subs) == 2
    assert all(s["requires_approval"] is True for s in subs)
    # Ordered topologically: "first" created before "second"
    assert subs[0]["title"].startswith("Clear directory")
    assert subs[1]["dependencies"] == [subs[0]["id"]]


def test_m2_resume_ordering_preserves_retry_count_and_completed_subtasks(client, db_session):
    from app.database.models import Task

    headers, _ = register_and_login(client, "m2_res@example.com", "M2 Resume")
    plan = client.post(
        "/api/v1/tasks/plan",
        json={
            "title": "Resume Check",
            "steps": [
                {"key": "s1", "title": "Summarize input"},
                {"key": "s2", "title": "Erase obsolete temp"},
            ],
        },
        headers=headers,
    )
    assert plan.status_code == 201, plan.text
    parent_id = plan.json()["id"]
    s1_id = plan.json()["subtasks"][0]["id"]
    s2_id = plan.json()["subtasks"][1]["id"]

    # Mark s1 completed and parent failed
    parent = db_session.query(Task).filter(Task.id == parent_id).first()
    s1 = db_session.query(Task).filter(Task.id == s1_id).first()
    parent.status = "failed"
    s1.status = "completed"
    db_session.commit()

    # 3 premature resume calls while s2 is unapproved MUST return 409 and NOT consume resume_count!
    for _ in range(3):
        denied = client.post(f"/api/v1/tasks/{parent_id}/resume", headers=headers)
        assert denied.status_code == 409
    db_session.refresh(parent)
    assert int((parent.checkpoint_json or {}).get("resume_count") or 0) == 0
    assert parent.status == "failed"

    # Running task cannot be resumed concurrently (400/409)
    parent.status = "running"
    db_session.commit()
    busy = client.post(f"/api/v1/tasks/{parent_id}/resume", headers=headers)
    assert busy.status_code in (400, 409)
    parent.status = "failed"
    db_session.commit()

    # Approve s2 -> resume runs ONLY s2 (never re-runs completed s1!)
    app_resp = client.post(f"/api/v1/tasks/{s2_id}/approve", headers=headers)
    assert app_resp.status_code == 200
    called_prompts: list[str] = []

    async def _fake_chat(*, messages, **kwargs):
        called_prompts.append(messages[-1].content)
        return ProviderChatResponse(content="Done s2", provider="gemini", model_id="mock", tokens_in=5, tokens_out=5)

    with patch("app.api.tasks.omni_router.route_chat", side_effect=_fake_chat):
        ok_res = client.post(f"/api/v1/tasks/{parent_id}/resume", headers=headers)
    assert ok_res.status_code == 200, ok_res.text
    assert ok_res.json()["status"] == "completed"
    assert len(called_prompts) == 1
    assert "Erase obsolete temp" in called_prompts[0]
    db_session.refresh(parent)
    assert int((parent.checkpoint_json or {}).get("resume_count") or 0) == 1
