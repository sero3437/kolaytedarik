# ==============================================================================
# İZLENEBİLİRLİK (OBSERVABILITY) — UÇUŞ KARA KUTUSU (tracer.py)
# Amacı:
# 1) LangGraph içindeki her düğümün (inventory, supplier_research, contract_rag,
#    procurement, human_approval, logistics vb.) çalışma süresini milisaniye
#    hassasiyetinde ölçmek.
# 2) Hangi düğümün başarıyla ("ok"), duraklamayla ("interrupted") veya hatayla
#    ("error") sonuçlandığını şirket (tenant_id) ve oturum (thread_id) bazlı
#    kayıt altına almak.
# 3) Kayıtları hem bellekte tutmak hem de isteğe bağlı olarak JSONL (her satırı
#    bir JSON kaydı olan metin dosyası) arşivine yazmak.
#
# Kısa Python Rehberi:
# - time.perf_counter(): Süre ölçmek için kullanılan en hassas Python kronometresi.
# - threading.Lock(): Paralel çalışan iki ajan aynı anda listeye/dosyaya yazarken
#   verilerin karışmasını önleyen kilit nesnesi (thread-safe koruma).
# - Path: Dosya ve klasör yollarını Windows/Linux uyumlu yöneten standart sınıf.
# - Callable[[GirdiTipi], DonusTipi]: Parametre olarak bir fonksiyon alabileceğimizi belirtir.
# - GraphInterrupt: LangGraph'ın interrupt() ile süreci duraklatmak için kullandığı özel sinyal.
#   KRİTİK: Bu sinyal kaydedildikten sonra "raise" ile mutlaka yukarı fırlatılmalıdır!
# ==============================================================================

import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal, Optional

from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphInterrupt
from pydantic import BaseModel, Field

from src.schemas.state import ProcurementState


class SpanRecord(BaseModel):
    """Graf içindeki tek bir düğüm (ajan) çalışmasına ait kara kutu kaydı (span)."""

    trace_id: str = Field(..., min_length=1, description="Tüm akışı birbirine bağlayan iz kimliği")
    thread_id: Optional[str] = Field(default=None, description="LangGraph oturum kimliği")
    tenant_id: str = Field(..., min_length=1, description="İşlemin ait olduğu şirket kimliği")
    product_id: Optional[str] = Field(default=None, description="İşlem yapılan ürün kodu")
    node_name: str = Field(..., min_length=1, description="Çalışan LangGraph düğümünün adı")
    status: Literal["ok", "interrupted", "error"] = Field(default="ok")
    duration_ms: float = Field(..., ge=0.0, description="Çalışma süresi (milisaniye)")
    started_at: str = Field(..., min_length=1, description="Başlangıç zaman damgası (UTC ISO)")
    finished_at: str = Field(..., min_length=1, description="Bitiş zaman damgası (UTC ISO)")
    error_message: Optional[str] = Field(default=None, description="Varsa hata mesajı")
    metadata: dict[str, object] = Field(default_factory=dict, description="Ek bağlam bilgileri")


class TraceSummary(BaseModel):
    """Bir iz (trace_id) veya oturum için hesaplanan özet performans karnesi."""

    trace_id: str
    tenant_id: Optional[str] = None
    span_count: int
    total_duration_ms: float
    slowest_node: Optional[str] = None
    slowest_duration_ms: float
    error_count: int
    interrupted_count: int
    nodes_executed: list[str]


class WorkflowTracer:
    """
    Paralel çalışmaya güvenli (thread-safe) kara kutu izleyici sınıfı.
    wrap_node() metodu ile herhangi bir LangGraph düğümünü sararak otomatik ölçüm yapar.
    """

    def __init__(self, jsonl_path: Optional[str] = None) -> None:
        self.jsonl_path: Optional[Path] = Path(jsonl_path) if jsonl_path else None
        if self.jsonl_path is not None:
            # Üst klasör (ör. data/traces/) yoksa otomatik oluştur
            self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        self._spans: list[SpanRecord] = []
        # threading.Lock(): Aynı anda çalışan paralel düğümlerin çakışmadan kayıt yazmasını sağlar
        self._lock = threading.Lock()

    def record_span(self, span: SpanRecord) -> SpanRecord:
        """Bir SpanRecord kaydını belleğe ve (yapılandırıldıysa) JSONL dosyasına güvenle yazar."""
        with self._lock:
            self._spans.append(span)
            if self.jsonl_path is not None:
                # "a" kipi (append): Eski satırları silmeden dosyanın sonuna yeni satır ekler
                with self.jsonl_path.open("a", encoding="utf-8") as handle:
                    handle.write(span.model_dump_json() + "\n")
        return span

    def wrap_node(
        self,
        node_name: str,
        fn: Callable[[ProcurementState], dict],
    ) -> Callable[[ProcurementState, RunnableConfig], dict]:
        """
        Bir LangGraph düğüm fonksiyonunu kronometre ve hata/duraklama yakalayıcıyla sarar.
        LangGraph 1.3.x 'config: RunnableConfig' parametresini otomatik olarak enjekte eder.
        """

        def traced_node(state: ProcurementState, config: RunnableConfig) -> dict:
            configurable = (config or {}).get("configurable", {})
            thread_id = configurable.get("thread_id")
            trace_id = configurable.get("trace_id") or (
                f"trace-{thread_id}" if thread_id else f"trace-{uuid.uuid4().hex[:8]}"
            )
            tenant_id = state.get("tenant_id") or "unknown"
            product_id = state.get("product_id")

            started_at = datetime.now(timezone.utc).isoformat()
            # time.perf_counter(): Milisaniye altı hassasiyette çalışan monotonik kronometre
            t0 = time.perf_counter()

            try:
                result = fn(state)
            except GraphInterrupt:
                # KRİTİK: interrupt() çağrıldığında LangGraph bu özel sinyali fırlatır.
                # Biz bunu 'interrupted' olarak kaydedip AYNEN yukarı fırlatmalıyız (raise);
                # yutarsak Human-in-the-Loop duraklaması bozulur!
                duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                finished_at = datetime.now(timezone.utc).isoformat()
                self.record_span(
                    SpanRecord(
                        trace_id=trace_id,
                        thread_id=thread_id,
                        tenant_id=tenant_id,
                        product_id=product_id,
                        node_name=node_name,
                        status="interrupted",
                        duration_ms=duration_ms,
                        started_at=started_at,
                        finished_at=finished_at,
                        metadata={"reason": "awaiting_human_approval"},
                    )
                )
                raise
            except Exception as exc:
                duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                finished_at = datetime.now(timezone.utc).isoformat()
                self.record_span(
                    SpanRecord(
                        trace_id=trace_id,
                        thread_id=thread_id,
                        tenant_id=tenant_id,
                        product_id=product_id,
                        node_name=node_name,
                        status="error",
                        duration_ms=duration_ms,
                        started_at=started_at,
                        finished_at=finished_at,
                        error_message=str(exc),
                    )
                )
                raise

            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            finished_at = datetime.now(timezone.utc).isoformat()
            metadata: dict[str, object] = {}
            if isinstance(result, dict):
                if "current_step" in result:
                    metadata["current_step"] = result["current_step"]
                if "status" in result:
                    metadata["status"] = result["status"]

            self.record_span(
                SpanRecord(
                    trace_id=trace_id,
                    thread_id=thread_id,
                    tenant_id=tenant_id,
                    product_id=product_id,
                    node_name=node_name,
                    status="ok",
                    duration_ms=duration_ms,
                    started_at=started_at,
                    finished_at=finished_at,
                    metadata=metadata,
                )
            )
            return result

        return traced_node

    def get_spans(
        self,
        tenant_id: Optional[str] = None,
        trace_id: Optional[str] = None,
        thread_id: Optional[str] = None,
    ) -> list[SpanRecord]:
        """Kayıtlı span listesini isteğe bağlı tenant/trace/thread filtresiyle döndürür."""
        with self._lock:
            spans = list(self._spans)

        if tenant_id is not None:
            spans = [s for s in spans if s.tenant_id == tenant_id]
        if trace_id is not None:
            spans = [s for s in spans if s.trace_id == trace_id]
        if thread_id is not None:
            spans = [s for s in spans if s.thread_id == thread_id]
        return spans

    def get_trace_summary(
        self,
        trace_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> TraceSummary:
        """Filtrelenen span kayıtları üzerinden toplam süre ve en yavaş düğüm özetini üretir."""
        spans = self.get_spans(
            tenant_id=tenant_id,
            trace_id=trace_id,
            thread_id=thread_id,
        )
        resolved_trace_id = trace_id or (spans[0].trace_id if spans else "none")
        resolved_tenant_id = tenant_id or (spans[0].tenant_id if spans else None)

        if not spans:
            return TraceSummary(
                trace_id=resolved_trace_id,
                tenant_id=resolved_tenant_id,
                span_count=0,
                total_duration_ms=0.0,
                slowest_node=None,
                slowest_duration_ms=0.0,
                error_count=0,
                interrupted_count=0,
                nodes_executed=[],
            )

        slowest = max(spans, key=lambda s: s.duration_ms)
        total_ms = round(sum(s.duration_ms for s in spans), 3)
        return TraceSummary(
            trace_id=resolved_trace_id,
            tenant_id=resolved_tenant_id,
            span_count=len(spans),
            total_duration_ms=total_ms,
            slowest_node=slowest.node_name,
            slowest_duration_ms=slowest.duration_ms,
            error_count=sum(1 for s in spans if s.status == "error"),
            interrupted_count=sum(1 for s in spans if s.status == "interrupted"),
            nodes_executed=[s.node_name for s in spans],
        )

    def clear(self) -> None:
        """Bellek içi kayıt listesini sıfırlar (JSONL arşiv dosyasına dokunmaz)."""
        with self._lock:
            self._spans.clear()
