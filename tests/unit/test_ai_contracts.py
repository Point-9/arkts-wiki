"""AI 最小响应外壳与服务错误契约（SRS 附录 G）。"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.service.ai_contracts import (
    AI_CONTRACT_VERSION,
    AI_ERROR_CONTRACT_VERSION,
    ERROR_CODES,
    AIErrorResponse,
    AIResponse,
    AuthenticationFailed,
    Citation,
    ModelTimeout,
    ModelUnavailable,
    PolicyBlocked,
    QuotaExceeded,
)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def citation(index: int = 1, **overrides) -> Citation:
    payload = {
        "index": index,
        "title": "Column 容器组件",
        "snapshot_url": "wiki://chunk/c1",
        "result_kind": "chunk",
        "chunk_id": "c1",
        "document_id": "d1",
        "revision_id": "r1",
    }
    payload.update(overrides)
    return Citation(**payload)


def response(**overrides) -> AIResponse:
    payload = {
        "contract_version": AI_CONTRACT_VERSION,
        "content": "建议使用 Column [1]。",
        "request_id": "req-1",
        "citations": (citation(),),
    }
    payload.update(overrides)
    return AIResponse(**payload)


class TestResponseShell:
    def test_serialisation_omits_empty_optional_fields(self):
        """附录 G：不要求空字段占位。

        空占位会诱使前端按固定模板渲染，而 AIA-003 要求报告结构随任务自适应。
        """
        payload = response(citations=()).to_dict()
        assert set(payload) == {"contract_version", "content", "request_id"}

    def test_content_is_required(self):
        """服务故障必须走 ErrorResponse，不得是一份空正文的报告。"""
        with pytest.raises(ValueError, match="AIErrorResponse"):
            response(content="")

    def test_request_id_is_required(self):
        with pytest.raises(ValueError, match="request_id"):
            response(request_id="")

    def test_citation_numbers_must_be_contiguous(self):
        """正文里的 [n] 靠序号关联；跳号会让编号指向错误的来源。"""
        with pytest.raises(ValueError, match="连续编号"):
            response(citations=(citation(1), citation(3)))

    def test_rejects_foreign_contract_version(self):
        with pytest.raises(ValueError, match=AI_CONTRACT_VERSION):
            response(contract_version="ai-response-contract-2.0.0")


class TestCitationFields:
    def test_snapshot_url_is_mandatory(self):
        """AIA-018：所有内容必须有内部 snapshot_url。"""
        with pytest.raises(ValueError, match="snapshot_url"):
            citation(snapshot_url="")

    def test_chunk_citation_requires_chunk_id(self):
        with pytest.raises(ValueError, match="chunk_id"):
            citation(chunk_id=None)

    def test_symbol_citation_requires_symbol_id(self):
        with pytest.raises(ValueError, match="symbol_id"):
            citation(result_kind="symbol", chunk_id=None, symbol_id=None)

    def test_null_fields_are_dropped_not_serialised(self):
        payload = citation().to_dict()
        assert "upstream_url" not in payload
        assert payload["snapshot_url"] == "wiki://chunk/c1"


class TestFrozenErrorTable:
    """附录 G 冻结表：同一故障在任何入口都必须是同一个状态码。"""

    @pytest.mark.parametrize("code,expected", sorted(ERROR_CODES.items()))
    def test_status_matches_frozen_table(self, code, expected):
        status, retryable = expected
        error = AIErrorResponse(
            contract_version=AI_ERROR_CONTRACT_VERSION,
            error_code=code,
            http_status=status,
            message="x",
            retryable=retryable,
            retry_after=1 if (retryable and code == "quota_exceeded") else None,
            request_id="req-1",
        )
        assert error.http_status == status

    def test_status_cannot_be_overridden(self):
        with pytest.raises(ValueError, match="必须是 503"):
            AIErrorResponse(
                contract_version=AI_ERROR_CONTRACT_VERSION,
                error_code="model_unavailable",
                http_status=500,
                message="x",
                retryable=True,
                request_id="req-1",
            )

    def test_unknown_error_code_rejected(self):
        with pytest.raises(ValueError, match="未冻结的错误码"):
            AIErrorResponse(
                contract_version=AI_ERROR_CONTRACT_VERSION,
                error_code="rate_limited",
                http_status=429,
                message="x",
                retryable=False,
                request_id="req-1",
            )

    def test_non_retryable_must_not_carry_retry_after(self):
        with pytest.raises(ValueError, match="retry_after"):
            AIErrorResponse(
                contract_version=AI_ERROR_CONTRACT_VERSION,
                error_code="policy_blocked",
                http_status=403,
                message="x",
                retryable=False,
                retry_after=30,
                request_id="req-1",
            )


class TestExceptionMapping:
    @pytest.mark.parametrize(
        "exc,code,status",
        [
            (AuthenticationFailed("a"), "authentication_failed", 401),
            (PolicyBlocked("b"), "policy_blocked", 403),
            (ModelTimeout("c"), "timeout", 504),
            (ModelUnavailable("d"), "model_unavailable", 503),
        ],
    )
    def test_exceptions_carry_frozen_codes(self, exc, code, status):
        body = exc.to_response("req-9").to_dict()
        assert (body["error_code"], body["http_status"]) == (code, status)

    def test_quota_without_recovery_window_is_not_retryable(self):
        """附录 G：配额硬限只有在有确定恢复窗口时才声明可重试。"""
        body = QuotaExceeded("满了").to_response("req-9").to_dict()
        assert body["retryable"] is False and body["retry_after"] is None

    def test_quota_with_recovery_window_is_retryable(self):
        body = QuotaExceeded("满了", retry_after=60).to_response("req-9").to_dict()
        assert body["retryable"] is True and body["retry_after"] == 60


class TestSchemaAgreement:
    """契约类与 schemas/ 下的 JSON Schema 必须描述同一件事。"""

    @pytest.fixture(scope="class")
    def validator(self):
        jsonschema = pytest.importorskip("jsonschema")
        return jsonschema

    def _schema(self, name):
        with open(os.path.join(REPO_ROOT, "schemas", name), encoding="utf-8") as handle:
            return json.load(handle)

    def test_response_matches_schema(self, validator):
        validator.validate(response().to_dict(), self._schema("ai_response-1.0.0.schema.json"))

    def test_minimal_response_matches_schema(self, validator):
        validator.validate(
            response(citations=()).to_dict(),
            self._schema("ai_response-1.0.0.schema.json"),
        )

    def test_error_matches_schema(self, validator):
        validator.validate(
            ModelTimeout("超时").to_response("req-1").to_dict(),
            self._schema("ai_error-1.0.0.schema.json"),
        )

    def test_schema_error_codes_match_frozen_table(self):
        schema = self._schema("ai_error-1.0.0.schema.json")
        assert set(schema["properties"]["error_code"]["enum"]) == set(ERROR_CODES)
