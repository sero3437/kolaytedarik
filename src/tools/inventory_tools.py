# ==============================================================================
# ENVANTER ARAÇLARI (inventory_tools.py)
# Amacı:
# 1) Deterministik Tetikleyici: Stok <= kritik seviye kontrolünü LLM harcamadan
#    doğrudan SQL/Python ile yapmak.
# 2) Inventory Agent Tools: Ajanın stok durumunu ve tüketim hızını hatasız
#    şekilde hesaplamasını sağlamak.
#
# Güvenlik Notu (Closure ile tenant_id enjeksiyonu):
# create_inventory_tools(repo, tenant_id) dış fonksiyonu tenant_id'yi sabitler.
# LLM'in gördüğü @tool fonksiyonlarında "tenant_id" parametresi HİÇ YOKTUR!
# ==============================================================================

from langchain_core.tools import tool
from src.db.repository import ProcurementRepository
from src.schemas.models import Product


def find_critical_stock_triggers(repo: ProcurementRepository, tenant_id: str) -> list[Product]:
    """
    DETERMİNİSTİK TETİKLEYİCİ (0 LLM maliyeti):
    Sadece mevcut_stok <= kritik_seviye koşulunu sağlayan ürünleri bulur.
    Eğer kritik ürün yoksa yapay zeka ajanları hiç uyandırılmaz.
    """
    return repo.list_critical_products(tenant_id=tenant_id)


def create_inventory_tools(repo: ProcurementRepository, tenant_id: str) -> list:
    """Belirli bir şirket (tenant_id) için güvenli envanter araçlarını üretir."""

    @tool
    def get_product_stock(product_id: str) -> dict:
        """Verilen ürün kodunun mevcut stok miktarını, kritik eşik değerini ve hedef stoğunu getirir."""
        product = repo.get_product(tenant_id=tenant_id, product_id=product_id)
        if product is None:
            return {"found": False, "product_id": product_id, "error": "Ürün bulunamadı."}
        return {"found": True, **product.model_dump()}

    @tool
    def analyze_stock_consumption(product_id: str, days: int = 30) -> dict:
        """
        Ürünün son N günlük stok çıkış hareketlerini analiz ederek günlük ortalama tüketim
        hızını, stoğun kaç gün yeteceğini ve hedef stoğa ulaşmak için gereken miktarı hesaplar.
        """
        product = repo.get_product(tenant_id=tenant_id, product_id=product_id)
        if product is None:
            return {"found": False, "product_id": product_id, "error": "Ürün bulunamadı."}

        movements = repo.get_stock_movements(tenant_id=tenant_id, product_id=product_id, days=days)

        # Sadece depodan çıkan (negatif) hareketleri topluyoruz (abs = mutlak değer).
        total_consumed = sum(abs(m.quantity_change) for m in movements if m.quantity_change < 0)

        # Hareket olan gün sayısına veya en az 1 güne bölerek günlük tüketim hızını bul.
        observed_days = len({m.movement_date for m in movements if m.quantity_change < 0})
        divisor_days = observed_days if observed_days > 0 else max(days, 1)
        daily_burn_rate = round(total_consumed / divisor_days, 2)

        # Mevcut stok bu hızla kaç gün yeter? (Sıfıra bölme hatasına karşı koruma!)
        days_until_stockout = (
            round(product.current_stock / daily_burn_rate, 1) if daily_burn_rate > 0 else None
        )

        # Mevcut stok + henüz teslim alınmamış açık siparişler birlikte değerlendirilir
        open_order_qty = repo.get_open_order_quantity(tenant_id=tenant_id, product_id=product_id)
        effective_stock = product.current_stock + open_order_qty

        # Hedef stoğa tamamlamak için gereken sipariş miktarı (açık siparişler yeterliyse 0)
        recommended_quantity = max(product.target_stock - effective_stock, 0)

        # Basit ve deterministik aciliyet sınıflandırması
        if recommended_quantity == 0:
            urgency = "low"
        elif product.current_stock == 0 or (days_until_stockout is not None and days_until_stockout <= 3):
            urgency = "critical"
        elif product.current_stock <= product.reorder_point:
            urgency = "high"
        else:
            urgency = "low"

        return {
            "found": True,
            "product_id": product.product_id,
            "product_name": product.name,
            "current_stock": product.current_stock,
            "reorder_point": product.reorder_point,
            "target_stock": product.target_stock,
            "open_order_quantity": open_order_qty,
            "effective_stock": effective_stock,
            "total_consumed_in_period": total_consumed,
            "observed_days": observed_days,
            "daily_burn_rate": daily_burn_rate,
            "days_until_stockout": days_until_stockout,
            "recommended_quantity": recommended_quantity,
            "suggested_urgency": urgency,
        }

    return [get_product_stock, analyze_stock_consumption]
