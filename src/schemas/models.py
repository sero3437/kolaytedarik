# ==============================================================================
# PYDANTIC v2 VERİ MODELLERİ (models.py)
# Amacı: Ajanlar arasında gidip gelen tüm verilerin kesin yapısını (şemasını)
# tanımlamaktır. LLM serbest metin değil, bu katı kurallara uyan JSON üretir.
#
# Kısa Python Rehberi:
# - class ModelAdi(BaseModel): Pydantic doğrulamalı bir veri şablonu tanımlar.
# - alan_adi: str -> Bu alan metin (yazı) olmak zorunda.
# - alan_adi: int -> Bu alan tam sayı olmak zorunda.
# - alan_adi: float -> Bu alan ondalıklı sayı olabilir (ör. 120.50).
# - Field(..., ge=0) -> "..." zorunlu alan demek; "ge=0" ise >= 0 (sıfır veya büyük) kuralıdır.
# - Field(..., gt=0) -> "gt=0" ise > 0 (kesinlikle sıfırdan büyük) kuralıdır.
# - Literal["a", "b"] -> Değer sadece bu listedeki sabit kelimelerden biri olabilir.
# ==============================================================================

from typing import Literal, Optional
from pydantic import BaseModel, Field


class Product(BaseModel):
    """Veritabanındaki bir ürünü ve stok eşiklerini temsil eder."""

    tenant_id: str = Field(..., min_length=1, description="Ürünün ait olduğu şirket (kiracı) kimliği")
    product_id: str = Field(..., min_length=1, description="Ürünün benzersiz kodu (ör. PRD-001)")
    name: str = Field(..., min_length=1, description="Ürünün okunabilir adı")
    sku: str = Field(..., min_length=1, description="Depo stok takip kodu (SKU)")
    current_stock: int = Field(..., ge=0, description="Depodaki mevcut adet (negatif olamaz)")
    reorder_point: int = Field(..., ge=0, description="Kritik stok eşiği (bu seviyede sipariş tetiklenir)")
    target_stock: int = Field(..., gt=0, description="Sipariş sonrası ulaşılmak istenen hedef stok")
    unit: str = Field(default="adet", description="Ölçü birimi (adet, kg, kutu vb.)")
    unit_budget_limit: Optional[float] = Field(
        default=None,
        gt=0,
        description="Varsa birim başına izin verilen azami bütçe limiti",
    )


class StockMovement(BaseModel):
    """Bir ürünün belirli bir tarihteki stok giriş veya çıkış hareketi."""

    tenant_id: str = Field(..., min_length=1)
    product_id: str = Field(..., min_length=1)
    movement_date: str = Field(..., min_length=1, description="ISO tarih (ör. 2026-12-01)")
    # Eksi değerler tüketim/satış çıkışını, artı değerler depoya girişi ifade eder.
    quantity_change: int = Field(..., description="Stok değişim miktarı (çıkış için negatif)")
    reason: str = Field(..., min_length=1, description="Hareket nedeni (uretim_tuketimi, sevkiyat vb.)")


class InventoryAnalysis(BaseModel):
    """Inventory Agent'ın stok durumu ve tüketim hızı hakkında ürettiği standart çıktı."""

    tenant_id: str = Field(..., min_length=1)
    product_id: str = Field(..., min_length=1)
    product_name: str = Field(..., min_length=1)
    current_stock: int = Field(..., ge=0)
    reorder_point: int = Field(..., ge=0)
    daily_burn_rate: float = Field(..., ge=0.0, description="Günlük ortalama tüketim hızı")
    days_until_stockout: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Mevcut hızla stoğun tamamen tükeneceği tahmini gün sayısı",
    )
    recommended_quantity: int = Field(..., ge=0, description="Önerilen sipariş miktarı (açık siparişler yeterliyse 0 olabilir)")
    urgency: Literal["low", "medium", "high", "critical"] = Field(
        ...,
        description="Aciliyet seviyesi (sadece bu 4 değerden biri olabilir)",
    )
    reasoning: str = Field(..., min_length=1, description="Ajanın miktar ve aciliyet gerekçesi")


class SupplierQuote(BaseModel):
    """Supplier Research Agent'ın bir tedarikçiden getirdiği fiyat teklifi."""

    tenant_id: str = Field(..., min_length=1)
    supplier_id: str = Field(..., min_length=1, description="Tedarikçi kodu (ör. SUP-A1)")
    supplier_name: str = Field(..., min_length=1, description="Tedarikçi firma adı")
    product_id: str = Field(..., min_length=1)
    unit_price: float = Field(..., gt=0, description="Birim fiyat (sıfırdan büyük olmalı)")
    currency: str = Field(default="TRY", min_length=1, description="Para birimi (TRY, USD, EUR)")
    lead_time_days: int = Field(..., gt=0, description="Teslim süresi (gün)")
    moq: int = Field(..., ge=1, description="Minimum Sipariş Miktarı (Minimum Order Quantity)")
    # le=5.0 -> "less than or equal to 5.0" yani 0.0 ile 5.0 arasında puan.
    reliability_score: float = Field(..., ge=0.0, le=5.0, description="Geçmiş performans puanı (0-5)")
    valid_until: str = Field(..., min_length=1, description="Teklifin son geçerlilik tarihi")


class ContractClause(BaseModel):
    """Contract Agent'ın (RAG) sözleşmelerden çıkardığı kaynaklı madde bilgisi."""

    tenant_id: str = Field(..., min_length=1)
    contract_id: str = Field(..., min_length=1, description="Sözleşme belge kodu")
    supplier_id: str = Field(..., min_length=1, description="İlgili tedarikçi kodu")
    clause_number: str = Field(..., min_length=1, description="Madde numarası (ör. Madde 4.2)")
    title: str = Field(..., min_length=1, description="Madde başlığı")
    summary: str = Field(..., min_length=1, description="Maddenin özeti")
    discount_rate: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Varsa sözleşmeden doğan indirim yüzdesi (%0-%100)",
    )
    payment_terms_days: Optional[int] = Field(
        default=None,
        ge=0,
        description="Varsa ödeme vadesi (gün)",
    )
    # Mühendislik kuralı: RAG çıktısında kaynak (citation) kesinlikle boş olamaz!
    citation: str = Field(
        ...,
        min_length=1,
        description="Belge adı, sayfa ve madde numarasını içeren zorunlu kaynak referansı",
    )
    # Sözleşmenin geçerli olduğu ürün kodları (ör. ["PRD-001"] veya tüm ürünler için ["all"])
    product_scope: list[str] = Field(
        default_factory=lambda: ["all"],
        description="Bu maddenin geçerli olduğu ürün kodları listesi veya ['all']",
    )


class CostBreakdown(BaseModel):
    """Python tool'u tarafından kuruşu kuruşuna hesaplanan maliyet dökümü."""

    unit_price: float = Field(..., gt=0)
    quantity: int = Field(..., gt=0)
    subtotal: float = Field(..., ge=0, description="İndirimsiz ara toplam (birim fiyat x miktar)")
    discount_rate: float = Field(..., ge=0.0, le=100.0, description="Uygulanan indirim yüzdesi")
    discount_amount: float = Field(..., ge=0, description="İndirim tutarı")
    net_total: float = Field(..., ge=0, description="İndirim sonrası net tutar")
    tax_rate: float = Field(..., ge=0.0, le=100.0, description="KDV oranı (%)")
    tax_amount: float = Field(..., ge=0, description="KDV tutarı")
    grand_total: float = Field(..., ge=0, description="KDV dahil genel toplam")
    currency: str = Field(default="TRY", min_length=1)


class SupplierComparisonItem(BaseModel):
    """Procurement Agent'ın tedarikçi seçerken yarıştırdığı her adayın özet kıyas satırı."""

    supplier_id: str = Field(..., min_length=1)
    supplier_name: str = Field(..., min_length=1)
    unit_price: float = Field(..., gt=0)
    grand_total: Optional[float] = Field(default=None, ge=0)
    discount_rate: float = Field(default=0.0, ge=0.0, le=100.0)
    lead_time_days: int = Field(..., gt=0)
    moq: int = Field(..., ge=1)
    reliability_score: float = Field(..., ge=0.0, le=5.0)
    status: Literal["selected", "alternative", "over_budget", "filtered_out"]
    reason: str = Field(..., min_length=1)
    # --- Faz 6A: Şeffaf karşılaştırma için opsiyonel ek alanlar (geriye dönük uyumlu) ---
    currency: str = Field(default="TRY", min_length=1)
    subtotal: Optional[float] = Field(default=None, ge=0)
    discount_amount: Optional[float] = Field(default=None, ge=0)
    net_total: Optional[float] = Field(default=None, ge=0)
    tax_rate: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    tax_amount: Optional[float] = Field(default=None, ge=0)
    valid_until: Optional[str] = Field(default=None)
    contract_citations: list[str] = Field(default_factory=list)
    discount_note: Optional[str] = Field(default=None)
    stock_arrives_in_time: Optional[bool] = Field(default=None)
    cheaper_than_selected: bool = Field(default=False)
    is_cheapest: bool = Field(default=False)
    is_fastest: bool = Field(default=False)
    is_most_reliable: bool = Field(default=False)
    elimination_reasons: list[str] = Field(default_factory=list)


class PurchaseRecommendation(BaseModel):
    """Procurement Agent'ın yetkili onayına sunduğu nihai satın alma önerisi."""

    tenant_id: str = Field(..., min_length=1)
    product_id: str = Field(..., min_length=1)
    selected_supplier_id: str = Field(..., min_length=1)
    selected_supplier_name: str = Field(..., min_length=1)
    quantity: int = Field(..., gt=0)
    cost_breakdown: CostBreakdown
    expected_delivery_days: int = Field(..., gt=0)
    applied_contract_citations: list[str] = Field(
        default_factory=list,
        description="Kararda dikkate alınan sözleşme kaynak referansları",
    )
    justification: str = Field(..., min_length=1, description="Tedarikçi seçim gerekçesi")
    risk_notes: list[str] = Field(default_factory=list, description="Varsa teslimat veya tedarik riskleri")
    compared_suppliers: list[SupplierComparisonItem] = Field(
        default_factory=list,
        description="Yarıştırılan ve elenen tüm aday tedarikçilerin karşılaştırma tablosu",
    )
    # --- Faz 6A: Seçim kuralı ve karar anında uygulanan sınırlar ---
    selection_rule: Optional[str] = Field(default=None)
    max_lead_time_days: Optional[int] = Field(default=None, gt=0)
    unit_budget_limit: Optional[float] = Field(default=None, gt=0)
    max_total_budget: Optional[float] = Field(default=None, gt=0)


class ApprovalDecision(BaseModel):
    """Human-in-the-Loop aşamasında yetkilinin verdiği onay/red kararı."""

    status: Literal["pending", "approved", "rejected"] = Field(default="pending")
    approver_name: Optional[str] = Field(default=None, description="Onaylayan veya reddeden yetkili")
    approver_user_id: Optional[str] = Field(default=None, description="Onaylayan yetkilinin benzersiz user_id değeri")
    comment: Optional[str] = Field(default=None, description="Yetkili notu / gerekçesi")
    override_reason: Optional[str] = Field(default=None, description="Alternatif tedarikçi seçildiyse zorunlu gerekçe")
    approved_supplier_id: Optional[str] = Field(default=None, description="Onay anında sabitlenen tedarikçi kodu")
    approved_grand_total: Optional[float] = Field(default=None, description="Onay anında sabitlenen KDV dahil toplam")
    decided_at: Optional[str] = Field(default=None, description="Karar zaman damgası")


class LogisticsOrder(BaseModel):
    """Logistics Agent'ın onay sonrası oluşturduğu resmi sipariş ve teslimat kaydı."""

    order_id: str = Field(..., min_length=1)
    tenant_id: str = Field(..., min_length=1)
    product_id: str = Field(..., min_length=1)
    supplier_id: str = Field(..., min_length=1)
    quantity: int = Field(..., gt=0)
    grand_total: float = Field(..., gt=0)
    currency: str = Field(default="TRY", min_length=1)
    status: Literal["created", "in_transit", "delivered", "cancelled"] = Field(default="created")
    estimated_delivery_date: str = Field(..., min_length=1)
    created_at: str = Field(..., min_length=1)
    initiated_by_user_id: Optional[str] = Field(default=None, description="Süreci başlatan kullanıcının user_id değeri")
    approved_by_user_id: Optional[str] = Field(default=None, description="Siparişi onaylayan yetkilinin user_id değeri")
