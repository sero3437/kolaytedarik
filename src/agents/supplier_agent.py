# ==============================================================================
# UZMAN AJAN 3: TEDARİKÇİ ARAŞTIRMA AJANI — SUPPLIER AGENT (supplier_agent.py)
# Amacı:
# 1) İhtiyaç duyulan sipariş miktarını karşılayabilecek tedarikçi tekliflerini
#    (MOQ ve teslimat süresi kriterleriyle) filtreleyip puanlamak.
# 2) AKILLI GERİ DÖNGÜ UYUMU: Eğer 1. turda (retry_count == 0) uygun teklif
#    bulunamayıp Procurement Agent tarafından geri gönderildiyse, 2. turda
#    teslimat süresi limitini esneterek (ör. 10 gün -> 20 gün) yeni adaylar bulur.
# ==============================================================================

from src.db.repository import ProcurementRepository
from src.schemas.models import SupplierQuote
from src.schemas.state import ProcurementState
from src.tools.supplier_tools import create_supplier_tools


def run_supplier_agent(
    state: ProcurementState,
    repo: ProcurementRepository,
    initial_max_lead_time_days: int = 10,
    retry_lead_time_step_days: int = 10,
) -> dict:
    """
    LangGraph grafında Contract Agent ile PARALEL çalışan tedarikçi araştırma düğümüdür.
    retry_count değerine bakarak her yeni turda teslim süresi kriterini kademeli esnetir.
    """
    tenant_id = state["tenant_id"]
    product_id = state["product_id"]
    inventory = state.get("inventory_analysis")
    required_quantity = inventory.recommended_quantity if inventory is not None else 1

    # Geri döngü sayacına göre teslim süresi sınırını hesapla:
    # Tur 1 (retry_count=0) -> 10 gün | Tur 2 (retry_count=1) -> 20 gün | Tur 3 -> 30 gün
    retry_count = state.get("retry_count", 0)
    max_lead_time_days = initial_max_lead_time_days + (retry_count * retry_lead_time_step_days)

    tools = {t.name: t for t in create_supplier_tools(repo=repo, tenant_id=tenant_id)}
    ranked_dicts = tools["filter_and_rank_quotes"].invoke(
        {
            "product_id": product_id,
            "required_quantity": required_quantity,
            "max_lead_time_days": max_lead_time_days,
        }
    )

    # Sadece SupplierQuote şemasının tanıdığı alanları alarak Pydantic listesine çeviriyoruz
    allowed_fields = set(SupplierQuote.model_fields.keys())
    quotes = [
        SupplierQuote(**{k: v for k, v in item.items() if k in allowed_fields})
        for item in ranked_dicts
    ]

    return {
        "supplier_quotes": quotes,
        "audit_log": [
            f"Supplier Research (tur {retry_count + 1}, max_teslimat={max_lead_time_days}g): "
            f"{len(quotes)} uygun teklif bulundu."
        ],
    }
