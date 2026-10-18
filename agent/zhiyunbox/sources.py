"""资料来源适配器。

- CorpusSource：读取本地受控语料（默认，用于本地体验与回归测试）。
- HttpDocumentSource：真实 HTTP 资料接口，按配置地址取数；未配置时不可用。

取数失败必须被显式记录为失败，不能显示成"没有变化"。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol

import httpx

from .deadline import DeadlineExceeded
from .models import Document


class SourceUnavailable(RuntimeError):
    """取数失败：与"无新材料"是不同的状态。"""


class DocumentSource(Protocol):
    source_id: str

    def search(self, company_id: str = "", project_id: str = "", since: str = "",
               limit: int = 20, timeout: float | None = None) -> list[Document]: ...

    def get(self, doc_id: str, timeout: float | None = None) -> Document: ...


class CorpusSource:
    """本地受控语料。语料只提供正文，事实仍由抽取环节从原文得出。"""

    source_id = "local-corpus"

    def __init__(self, index_path: str | Path, policy_id: str = "local-corpus-v1") -> None:
        self.index_path = Path(index_path)
        self.policy_id = policy_id
        self.root = self.index_path.parent
        if not self.index_path.exists():
            raise SourceUnavailable(f"语料索引不存在：{self.index_path}")
        data = json.loads(self.index_path.read_text(encoding="utf-8"))
        self.policy_id = data.get("policy_id", policy_id)
        self.source_id = data.get("source_id", self.source_id)
        self._docs: dict[str, Document] = {}
        for d in data.get("documents", []):
            file_path = self.root / d["file"]
            content = file_path.read_text(encoding="utf-8") if file_path.exists() else ""
            self._docs[d["doc_id"]] = Document(
                doc_id=d["doc_id"],
                source_id=self.source_id,
                policy_id=self.policy_id,
                company_id=d.get("company_id", ""),
                company_name=d.get("company_name", ""),
                project_id=d.get("project_id", ""),
                project_name=d.get("project_name", ""),
                title=d.get("title", ""),
                doc_type=d.get("doc_type", ""),
                published_at=d.get("published_at", ""),
                url=d.get("url", ""),
                content=content,
            )

    def _sort_key(self, d: Document) -> tuple[str, str]:
        # 稳定排序键：(披露日, 文档ID)。同一天多份材料时靠 doc_id 打破平局，
        # 否则"取前一页最后一份的披露日"当游标会把同日剩余材料永久跳过。
        return (d.published_at or "", d.doc_id or "")

    @staticmethod
    def cursor_of(doc: Document) -> str:
        """稳定游标：披露日|文档ID。"""
        return f"{doc.published_at or ''}|{doc.doc_id or ''}"

    @staticmethod
    def after_cursor(since: str) -> tuple[str, str]:
        if not since:
            return ("", "")
        if "|" in since:
            date, doc_id = since.split("|", 1)
            return (date, doc_id)
        return (since, "")

    def search(self, company_id: str = "", project_id: str = "", since: str = "",
               limit: int = 20) -> list[Document]:
        docs = list(self._docs.values())
        if company_id:
            docs = [d for d in docs if d.company_id == company_id]
        if project_id:
            # 同公司其他项目的材料也要取回，才能在校验阶段排除"另一项目"
            docs = [d for d in docs if d.project_id == project_id]
        if since:
            since_date, since_id = self.after_cursor(since)
            if since_id:
                # 复合游标：严格大于上一页最后一份，同日剩余材料不会丢失
                docs = [d for d in docs if self._sort_key(d) > (since_date, since_id)]
            else:
                docs = [d for d in docs if (d.published_at or "") >= since_date]
        docs.sort(key=self._sort_key)
        return docs[:limit]

    def get(self, doc_id: str) -> Document:
        if doc_id not in self._docs:
            raise SourceUnavailable(f"语料中无此文档：{doc_id}")
        return self._docs[doc_id]

    def all(self) -> list[Document]:
        return sorted(self._docs.values(), key=lambda d: d.published_at)


class HttpDocumentSource:
    """真实资料接口适配器。

    约定：GET {base_url}/documents?company_id=&since=&limit= 返回
    {"documents":[{doc_id,company_id,company_name,project_id,project_name,title,
                   doc_type,published_at,url,content}]}
    未配置 base_url 时明确不可用，不伪装成"无新材料"。
    """

    source_id = "http-source"

    def __init__(self, base_url: str, timeout: float = 20.0, policy_id: str = "http-v1") -> None:
        if not base_url:
            raise SourceUnavailable("未配置资料接口地址（ZHIYUNBOX_SOURCE_URL）")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.policy_id = policy_id

    def _request_json(self, path: str, *, timeout: float | None = None, **kwargs) -> Any:
        error = ""
        try:
            response = httpx.get(f"{self.base_url}{path}", **kwargs,
                                 timeout=timeout if timeout is not None else self.timeout)
            response.raise_for_status()
        except DeadlineExceeded:
            raise  # 业务预算耗尽保持未完成语义，不转成来源空结果。
        except httpx.TimeoutException:
            error = "资料接口网络超时"
        except httpx.HTTPStatusError as exc:
            error = f"资料接口HTTP状态失败（{exc.response.status_code}）"
        except httpx.RequestError:
            error = "资料接口网络失败"
        except Exception:
            error = "资料接口请求失败"
        if error:
            # 在except之外抛出，原异常的URL、正文及密钥不留在cause/context。
            raise SourceUnavailable(error) from None
        try:
            return response.json()
        except ValueError:
            pass
        raise SourceUnavailable("资料接口JSON解析失败") from None

    @staticmethod
    def _envelope(data: Any) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise SourceUnavailable("资料接口响应结构无效") from None
        if data.get("error") or data.get("errors"):
            raise SourceUnavailable("资料接口响应包含错误信号") from None
        return data

    def _document(self, data: Any, expected_id: str = "") -> Document:
        data = self._envelope(data)
        fields = ("company_id", "company_name", "project_id", "project_name", "title",
                  "doc_type", "published_at", "url", "content", "text", "policy_id")
        raw_id = data.get("doc_id") or data.get("id")
        if expected_id and not ({"doc_id", "id"} & data.keys()):
            # 单份接口可由请求路径绑定身份，但空对象/纯错误对象不是文档。
            if not any(key in data for key in fields):
                raise SourceUnavailable("资料接口响应结构无效") from None
            raw_id = expected_id
        if (isinstance(raw_id, bool) or not isinstance(raw_id, (str, int))
                or not str(raw_id).strip() or (expected_id and str(raw_id) != expected_id)):
            raise SourceUnavailable("资料接口文档标识无效") from None
        if any(key in data and not isinstance(data[key], str) for key in fields):
            raise SourceUnavailable("资料接口文档字段类型无效") from None
        values = {key: data[key] for key in fields if key in data and key != "text"}
        values["content"] = data.get("content", "") or data.get("text", "")
        values.setdefault("policy_id", self.policy_id)
        return Document(doc_id=str(raw_id), source_id=self.source_id, **values)

    def search(self, company_id: str = "", project_id: str = "", since: str = "",
               limit: int = 20, timeout: float | None = None) -> list[Document]:
        params: dict[str, Any] = {"limit": limit}
        if company_id:
            params["company_id"] = company_id
        if project_id:
            params["project_id"] = project_id
        if since:
            params["since"] = since
        payload = self._envelope(self._request_json("/documents", params=params, timeout=timeout))
        if not isinstance(payload.get("documents"), list):
            raise SourceUnavailable("资料接口响应结构无效") from None
        return [self._document(data) for data in payload["documents"]]

    def get(self, doc_id: str, timeout: float | None = None) -> Document:
        return self._document(self._request_json(f"/documents/{doc_id}", timeout=timeout), doc_id)


def build_source(settings) -> DocumentSource:
    mode = str(getattr(settings, "source_mode", "corpus") or "corpus").lower()
    if mode == "http":
        return HttpDocumentSource(settings.http_base_url or "", timeout=settings.request_timeout)
    if mode in ("announcements", "announcement", "szse"):
        # 公开公告进同一条查证链路：CheckService/工具/核验/提醒/调度都用它
        from .announcement_source import build_announcement_source

        return build_announcement_source(settings)
    if mode == "cninfo":
        from .announcement_source import build_announcement_source
        from .cninfo import CninfoAnnouncementSource

        return build_announcement_source(settings, source_class=CninfoAnnouncementSource)
    if mode == "corpus":
        return CorpusSource(settings.corpus_dir / "index.json")
    raise ValueError(f"不支持的资料来源：{mode}；请选择 corpus、http、announcements 或 cninfo")
