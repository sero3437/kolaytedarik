# ==============================================================================
# ORTAK DURUM / SHARED STATE (state.py)
# Amacı: LangGraph içindeki tüm düğümlerin (ajanların) okuyup güncellediği
# merkezi "satın alma klasörünü" tanımlamaktır.
#
# Kritik Kavram — REDUCER (Annotated[list[str], operator.add]):
# Paralel çalışan iki ajan (ör. Supplier Research ve Contract Agent) aynı anda
# "audit_log" listesine kayıt yazmak isterse, normalde birbirinin verisini ezerler.
# "operator.add" kuralı LangGraph'a şunu söyler:
#   "Eski listeyi silme! Yeni gelen listeyi eskisinin ucuna ekle (birleştir)."
# ==============================================================================

import operator  # Python'ın standart toplama/birleştirme fonksiyonlarını içerir (operator.add)
from typing import Annotated, Optional, TypedDict

from src.schemas.models import (
    ApprovalDecision,
    ContractClause,
    InventoryAnalysis,
    LogisticsOrder,
    PurchaseRecommendation,
    SupplierQuote,
)


# TypedDict: Sözlük (key -> value) yapısındadır ama her anahtarın veri tipi önceden bellidir.
class ProcurementState(TypedDict):
    """Tüm satın alma iş akışı boyunca düğümler arasında taşınan ortak durum."""

    # --- Kimlik ve Tetikleyici Bilgileri ---
    tenant_id: str        # İşlemin ait olduğu şirket (Multi-Tenant izolasyon anahtarı)
    product_id: str       # Sipariş süreci başlatılan ürünün kodu
    trigger_reason: str   # Sürecin neden başladığı (ör. "critical_stock")
    thread_id: Optional[str]  # Oturum (workflow) kimliği; DB'de mükerrer siparişi engeller
    initiated_by_user_id: Optional[str]  # Süreci başlatan kullanıcının benzersiz user_id değeri

    # --- Ajanların Doldurduğu Ayrık Alanlar (Her alanın tek bir sahibi vardır) ---
    inventory_analysis: Optional[InventoryAnalysis]      # Inventory Agent doldurur
    supplier_quotes: list[SupplierQuote]                 # Supplier Research Agent doldurur
    contract_clauses: list[ContractClause]               # Contract Agent (RAG) doldurur
    recommendation: Optional[PurchaseRecommendation]     # Procurement Agent doldurur
    approval: Optional[ApprovalDecision]                 # Human-in-the-Loop aşaması doldurur
    logistics_order: Optional[LogisticsOrder]            # Logistics Agent doldurur

    # --- Akış ve Döngü Kontrol Alanları ---
    retry_count: int      # Uygun teklif bulunamadığında kaç kez geri dönüldüğü
    max_retries: int      # Sonsuz döngüyü önlemek için izin verilen maksimum dönüş sayısı
    current_step: str     # Sürecin şu an hangi aşamada olduğu
    status: str           # Genel süreç durumu (ör. "in_progress", "awaiting_approval", "completed")

    # --- Ortak Yazılan Loglar (REDUCER ile korunur!) ---
    # Annotated[AsılTip, BirleştirmeKuralı]: Paralel dallar aynı anda yazdığında liste birleşir.
    audit_log: Annotated[list[str], operator.add]
    errors: Annotated[list[str], operator.add]
    # Faz 6A: Tüm teklifler elense bile karşılaştırma tablosunu ve sınırları saklar
    comparison_snapshot: Optional[dict]


def create_initial_state(
    tenant_id: str,
    product_id: str,
    trigger_reason: str = "critical_stock",
    max_retries: int = 2,
    thread_id: Optional[str] = None,
    initiated_by_user_id: Optional[str] = None,
) -> ProcurementState:
    """Yeni bir satın alma iş akışı başlatmak için temiz bir başlangıç State'i üretir."""
    return ProcurementState(
        tenant_id=tenant_id,
        product_id=product_id,
        trigger_reason=trigger_reason,
        thread_id=thread_id,
        initiated_by_user_id=initiated_by_user_id,
        inventory_analysis=None,
        supplier_quotes=[],
        contract_clauses=[],
        recommendation=None,
        approval=None,
        logistics_order=None,
        retry_count=0,
        max_retries=max_retries,
        current_step="initialized",
        status="in_progress",
        audit_log=[f"Süreç başlatıldı: tenant={tenant_id}, product={product_id}, neden={trigger_reason}"],
        errors=[],
        comparison_snapshot=None,
    )
