# ==============================================================================
# ÇOK KİRACILI GÜVENLİK VE ROL TABANLI YETKİLENDİRME — RBAC (tenant_context.py)
# Amacı:
# 1) Her işlemde kullanıcının şirket (tenant_id), ad ve rol bilgisini taşıyan
#    doğrulanmış bir dijital yaka kartı (TenantContext) tanımlamak.
# 2) ŞİRKET KİLİDİ (Cross-Tenant Guard): Alpha şirketinin kullanıcısı Beta
#    şirketinin verisine veya oturumuna ASLA dokunamaz.
# 3) ROL KİLİDİ (RBAC — Role-Based Access Control): Aynı şirket içinde bile
#    yalnızca "approver" veya "admin" rolüne sahip kişiler sipariş onaylayabilir;
#    "viewer" (izleyici) süreç başlatamaz veya onay veremez.
#
# Kısa Python Rehberi:
# - Literal["a", "b"]: Değişkenin yalnızca bu sabit kelimelerden biri olabileceğini söyler.
# - dict[str, set[str]]: Anahtarı metin (rol adı), değeri benzersiz izin kümesi (set) olan sözlük.
# - @field_validator(...): Pydantic modelindeki bir alanı kaydedilmeden önce kontrol eden kural.
# - raise PermissionError(...): Yetkisiz erişim olduğunda işlemi durduran yerleşik Python hatası.
# - uuid.uuid4().hex[:8]: Her istek için rastgele 8 karakterlik benzersiz takip kodu üretir.
# ==============================================================================

import uuid
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

# Sistemdeki sabit roller ve izin verilen işlem türleri (Literal tip kısıtlaması)
RoleType = Literal["viewer", "operator", "approver", "admin"]
ActionType = Literal["view", "start_workflow", "approve_order", "manage_tenant"]

# Her rolün yapabileceği işlemlerin merkezi izin matrisi.
# "set" (küme) yapısı sayesinde "action in ROLE_PERMISSIONS[role]" kontrolü çok hızlıdır.
ROLE_PERMISSIONS: dict[str, set[str]] = {
    "viewer": {"view"},
    "operator": {"view", "start_workflow"},
    "approver": {"view", "start_workflow", "approve_order"},
    "admin": {"view", "start_workflow", "approve_order", "manage_tenant"},
}


class TenantContext(BaseModel):
    """Her işlemde taşınan doğrulanmış kullanıcı ve şirket kimlik kartı."""

    tenant_id: str = Field(..., min_length=1, description="Kullanıcının ait olduğu şirket kimliği")
    user_name: str = Field(..., min_length=1, description="İşlemi yapan kullanıcının adı")
    role: RoleType = Field(default="operator", description="Rol tabanlı yetki seviyesi")
    # default_factory: Her yeni TenantContext oluşturulduğunda otomatik benzersiz request_id üretir.
    request_id: str = Field(
        default_factory=lambda: f"req-{uuid.uuid4().hex[:8]}",
        description="İzlenebilirlik (observability) için benzersiz istek kodu",
    )

    @field_validator("tenant_id", "user_name")
    @classmethod
    def _strip_and_require_non_empty(cls, value: str) -> str:
        """Baş/son boşlukları temizler; sadece boşluklardan oluşan geçersiz değerleri reddeder."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Bu alan boş veya sadece boşluk karakterlerinden oluşamaz.")
        return cleaned


def assert_same_tenant(
    context: TenantContext,
    resource_tenant_id: str,
    resource_label: str = "kaynak",
) -> None:
    """
    Şirketler arası (Cross-Tenant) erişim kilidi.
    Kullanıcının şirketi ile hedeflenen kaynağın şirketi eşleşmezse PermissionError fırlatır.
    """
    if context.tenant_id != resource_tenant_id:
        raise PermissionError(
            f"Cross-Tenant yetki ihlali: '{context.user_name}' ({context.tenant_id}), "
            f"'{resource_tenant_id}' şirketine ait {resource_label} üzerinde işlem yapamaz!"
        )


def authorize_tenant_action(
    context: TenantContext,
    action: ActionType,
    resource_tenant_id: Optional[str] = None,
    resource_label: str = "kaynak",
) -> None:
    """
    İki aşamalı yetki denetimi:
      1) resource_tenant_id verilmişse önce şirket izolasyonunu doğrular.
      2) Ardından kullanıcının rolünün (RBAC) bu işleme izin verip vermediğini kontrol eder.
    """
    if resource_tenant_id is not None:
        assert_same_tenant(
            context=context,
            resource_tenant_id=resource_tenant_id,
            resource_label=resource_label,
        )

    allowed_actions = ROLE_PERMISSIONS[context.role]
    if action not in allowed_actions:
        raise PermissionError(
            f"Rol yetki ihlali (RBAC): '{context.user_name}' (rol='{context.role}') "
            f"'{action}' işlemini yapma yetkisine sahip değil!"
        )


def authorize_approval(context: TenantContext, resource_tenant_id: str) -> None:
    """
    Human-in-the-Loop onay/red adımı için kısayol güvenlik kapısı.
    Hem aynı şirket hem de 'approver' veya 'admin' rolü şartını birlikte zorunlu kılar.
    """
    authorize_tenant_action(
        context=context,
        action="approve_order",
        resource_tenant_id=resource_tenant_id,
        resource_label="satın alma oturumu",
    )
