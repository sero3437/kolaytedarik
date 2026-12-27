# ==============================================================================
# YAPISAL SÖZLEŞME PARÇALAYICI (chunker.py)
# Amacı: Sözleşme belgelerini rastgele karakter sayısından (kör kesim) değil,
# doğrudan "Madde 1", "Madde 4.2" başlıklarından bölmektir.
# Böylece bir indirim veya ceza maddesi asla ortadan ikiye kopmaz.
#
# Ayrıca her parçaya (chunk) zorunlu etiketler (metadata: tenant_id, supplier_id,
# status) ve kesin kaynak adresi (citation) yapıştırılır.
# ==============================================================================

from datetime import datetime, timezone
import re
from pathlib import Path
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, Field


class ContractChunk(BaseModel):
    """Vektör veritabanına ve BM25 indeksine kaydedilecek tek bir sözleşme parçası."""

    chunk_id: str = Field(..., min_length=1, description="Parçanın benzersiz kimliği")
    text: str = Field(..., min_length=1, description="Madde başlığı ve içeriğinin tam metni")
    tenant_id: str = Field(..., min_length=1, description="Şirket (kiracı) kimliği")
    contract_id: str = Field(..., min_length=1, description="Sözleşme belge kodu")
    supplier_id: str = Field(..., min_length=1, description="Tedarikçi kodu")
    supplier_name: str = Field(..., min_length=1, description="Tedarikçi firma adı")
    status: Literal["active", "expired", "draft"] = Field(
        ...,
        description="Sözleşmenin geçerlilik durumu (sadece 'active' olanlar sorgulanmalı)",
    )
    effective_year: int = Field(..., ge=2000, description="Sözleşme yılı")
    clause_number: str = Field(..., min_length=1, description="Madde numarası (ör. Madde 4.2)")
    title: str = Field(..., min_length=1, description="Madde başlığı")
    source_file: str = Field(..., min_length=1, description="Kaynak dosya adı")
    citation: str = Field(..., min_length=1, description="Zorunlu kaynak gösterim metni")
    product_scope: list[str] = Field(
        default_factory=lambda: ["all"],
        description="Sözleşmenin geçerli olduğu ürün kodları veya ['all']",
    )
    start_date: Optional[str] = Field(default=None, description="Başlangıç tarihi (YYYY-MM-DD)")
    end_date: Optional[str] = Field(default=None, description="Bitiş tarihi (YYYY-MM-DD)")


# Sözleşme başındaki "--- ... ---" YAML üst bilgi bloğunu yakalayan düzenli ifade (regex)
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)

# "## Madde 4.2: Toplu Alım İskontosu" biçimindeki başlıkları yakalayan düzenli ifade
_CLAUSE_HEADING_RE = re.compile(r"^##\s+(Madde\s+[\d.]+)\s*:\s*(.+)$", re.MULTILINE)


def _split_long_clause(body: str, max_chars: int, overlap: int) -> list[str]:
    """
    Eğer tek bir madde çok uzunsa, cümle veya paragraf sınırından küçük bir örtüşmeyle
    (overlap) alt parçalara böler. Böylece cümleler yarım kalmaz.
    """
    cleaned = body.strip()
    if len(cleaned) <= max_chars:
        return [cleaned]

    parts: list[str] = []
    start = 0
    while start < len(cleaned):
        end = min(start + max_chars, len(cleaned))
        if end < len(cleaned):
            # Mümkünse cümle sonundan (nokta + boşluk) veya satır sonundan kes
            split_pos = max(cleaned.rfind(". ", start, end), cleaned.rfind("\n", start, end))
            if split_pos > start + (max_chars // 2):
                end = split_pos + 1
        parts.append(cleaned[start:end].strip())
        if end >= len(cleaned):
            break
        # Bir sonraki parça, bağlam kopmasın diye önceki parçanın son 'overlap' karakteriyle başlar
        start = max(0, end - overlap)
    return [p for p in parts if p]


def parse_and_chunk_contract(
    file_path: Path,
    max_chars: int = 1200,
    overlap: int = 150,
) -> list[ContractChunk]:
    """
    Tek bir Markdown sözleşme dosyasını okur, üst verisini (metadata) çıkarır ve
    madde sınırlarından ContractChunk listesine dönüştürür.
    """
    raw_content = file_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    match = _FRONTMATTER_RE.match(raw_content)
    if not match:
        raise ValueError(f"Sözleşme dosyasında YAML üst bilgisi (frontmatter) bulunamadı: {file_path}")

    frontmatter_raw, body = match.group(1), match.group(2)
    meta = yaml.safe_load(frontmatter_raw) or {}

    required_keys = ("contract_id", "tenant_id", "supplier_id", "supplier_name", "status", "effective_year")
    for key in required_keys:
        if key not in meta:
            raise ValueError(f"{file_path.name} içinde zorunlu metadata eksik: {key}")

    headings = list(_CLAUSE_HEADING_RE.finditer(body))
    if not headings:
        raise ValueError(f"{file_path.name} içinde '## Madde X: Başlık' biçiminde madde bulunamadı.")

    # Ürün kapsamı (product_scope): list[str] veya 'all'; eksikse geriye dönük uyumlu ['all']
    raw_scope = meta.get("product_scope", "all")
    if isinstance(raw_scope, str):
        cleaned_scope = raw_scope.strip()
        product_scope = ["all"] if not cleaned_scope or cleaned_scope.lower() == "all" else [cleaned_scope]
    elif isinstance(raw_scope, list):
        product_scope = [str(item).strip() for item in raw_scope if str(item).strip()] or ["all"]
    else:
        product_scope = ["all"]

    raw_start = meta.get("start_date")
    raw_end = meta.get("end_date")
    start_date = str(raw_start).strip() if raw_start is not None and str(raw_start).strip() else None
    end_date = str(raw_end).strip() if raw_end is not None and str(raw_end).strip() else None

    # Sözleşme bitiş/başlangıç tarihi verilmişse 'expired' durumunu tarihten türet
    raw_status = str(meta["status"]).strip().lower()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    derived_status: Literal["active", "expired", "draft"]
    if raw_status == "draft":
        derived_status = "draft"
    elif end_date is not None and today_str > end_date:
        derived_status = "expired"
    elif start_date is not None and today_str < start_date:
        derived_status = "draft"
    elif raw_status == "expired":
        derived_status = "expired"
    else:
        derived_status = "active"

    source_file = file_path.name
    contract_id = str(meta["contract_id"])
    chunks: list[ContractChunk] = []

    for index, heading in enumerate(headings):
        clause_number = heading.group(1).strip()
        title = heading.group(2).strip()

        # Bu maddenin metni, başlığın bittiği yerden bir sonraki maddenin başladığı yere kadardır
        content_start = heading.end()
        content_end = headings[index + 1].start() if index + 1 < len(headings) else len(body)
        clause_body = body[content_start:content_end].strip()

        sub_parts = _split_long_clause(clause_body, max_chars=max_chars, overlap=overlap)
        clause_slug = re.sub(r"[^a-zA-Z0-9]+", "_", clause_number).strip("_").lower()

        for part_idx, part_text in enumerate(sub_parts, start=1):
            # Arama kalitesi için başlık + tedarikçi adı + madde metnini birlikte saklıyoruz
            full_text = (
                f"[{meta['supplier_name']} | {clause_number}: {title}]\n"
                f"{part_text}"
            )
            citation = f"{source_file} | {clause_number} | {contract_id}"
            chunk_id = f"{contract_id}__{clause_slug}__{part_idx}"

            chunks.append(
                ContractChunk(
                    chunk_id=chunk_id,
                    text=full_text,
                    tenant_id=str(meta["tenant_id"]),
                    contract_id=contract_id,
                    supplier_id=str(meta["supplier_id"]),
                    supplier_name=str(meta["supplier_name"]),
                    status=derived_status,
                    effective_year=int(meta["effective_year"]),
                    clause_number=clause_number,
                    title=title,
                    source_file=source_file,
                    citation=citation,
                    product_scope=product_scope,
                    start_date=start_date,
                    end_date=end_date,
                )
            )

    return chunks


def load_all_contract_chunks(contracts_dir: str | Path = "data/contracts") -> list[ContractChunk]:
    """Belirtilen klasördeki tüm .md sözleşme dosyalarını okuyup parçalara böler."""
    directory = Path(contracts_dir)
    if not directory.exists():
        raise FileNotFoundError(f"Sözleşme klasörü bulunamadı: {directory}")

    all_chunks: list[ContractChunk] = []
    # sorted(...) ile dosyaların her zaman aynı deterministik sırada okunmasını garantiliyoruz
    for md_file in sorted(directory.glob("*.md")):
        all_chunks.extend(parse_and_chunk_contract(md_file))
    return all_chunks
