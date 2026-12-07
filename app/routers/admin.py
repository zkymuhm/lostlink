"""Halaman admin: persetujuan klaim (KF-13), semua laporan dan pengguna (KF-14). Semua butuh peran admin (KNF-04)."""
from datetime import datetime

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from ..auth import require_admin
from ..config import UPLOAD_DIR
from ..database import get_db
from ..models import Item, Match, User, Verification
from ..templating import templates

router = APIRouter(prefix="/admin")


def _klaim_rows(db: Session, status: str):
    q = (select(Verification, Match, User).join(Match, Verification.match_id == Match.id)
         .join(User, User.id == Verification.claimant_id))
    q = q.where(Verification.keputusan_admin.is_(None)) if status == "menunggu" else q.where(Verification.keputusan_admin.is_not(None))
    rows = []
    for v, m, u in db.execute(q.order_by(Verification.id.desc())).all():
        rows.append({"v": v, "m": m, "pengklaim": u, "lost": db.get(Item, m.lost_item_id), "found": db.get(Item, m.found_item_id)})
    return rows


@router.get("/klaim")
def daftar_klaim(request: Request, id: int | None = None, status: str = "menunggu", q: str = "",
                 admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    rows = _klaim_rows(db, status)
    if q.strip():
        k = q.strip().lower()
        rows = [r for r in rows if k in r["pengklaim"].nama.lower() or k in (r["found"].nama or "").lower()
                or k in r["found"].deskripsi.lower() or k in r["lost"].deskripsi.lower()]
    jumlah = {"menunggu": db.scalar(select(func.count(Verification.id)).where(Verification.keputusan_admin.is_(None))),
              "selesai": db.scalar(select(func.count(Verification.id)).where(Verification.keputusan_admin.is_not(None)))}
    pilih = next((r for r in rows if r["v"].id == id), rows[0] if rows else None)
    return templates.TemplateResponse(request, "admin/klaim.html", {
        "user": admin, "rows": rows, "pilih": pilih, "status": status, "q": q, "jumlah": jumlah,
        "aktif": "Persetujuan klaim", "flash": request.session.pop("flash", None)})


@router.get("/klaim/{vid}")
def banding_klaim(vid: int, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Halaman perbandingan lengkap satu klaim: foto, ciri khusus, dan data kedua laporan berdampingan."""
    v = db.get(Verification, vid)
    if v is None:
        raise HTTPException(404, "Klaim tidak ditemukan.")
    m = db.get(Match, v.match_id)
    lost, found = db.get(Item, m.lost_item_id), db.get(Item, m.found_item_id)
    antre = [r["v"].id for r in reversed(_klaim_rows(db, "menunggu"))]  # urut dari yang paling lama menunggu
    nav = {"total": len(antre), "posisi": 0, "sebelum": None, "berikut": None}
    if vid in antre:
        i = antre.index(vid)
        nav.update(posisi=i + 1, sebelum=antre[i - 1] if i else None, berikut=antre[i + 1] if i + 1 < len(antre) else None)
    klaim_lain = db.scalar(select(func.count(Verification.id)).join(Match, Verification.match_id == Match.id)
                           .where(Match.found_item_id == found.id, Verification.keputusan_admin.is_(None), Verification.id != v.id))
    return templates.TemplateResponse(request, "admin/banding.html", {
        "user": admin, "v": v, "m": m, "lost": lost, "found": found, "nav": nav, "klaim_lain": klaim_lain,
        "pengklaim": db.get(User, v.claimant_id), "penemu": db.get(User, found.user_id),
        "aktif": "Persetujuan klaim", "flash": request.session.pop("flash", None)})


def _tujuan_lanjut(db: Session, lanjut: str) -> str:
    """Setelah memutuskan dari halaman perbandingan, langsung buka klaim berikutnya yang masih menunggu."""
    if lanjut:
        sisa = _klaim_rows(db, "menunggu")
        if sisa:
            return f"/admin/klaim/{sisa[-1]['v'].id}"
    return "/admin/klaim"


def _putuskan(db: Session, vid: int, admin: User, setuju: bool) -> Verification:
    v = db.get(Verification, vid)
    if v is None or v.keputusan_admin:
        raise HTTPException(404, "Klaim tidak ditemukan atau sudah diputuskan.")
    m = db.get(Match, v.match_id)
    lost, found = db.get(Item, m.lost_item_id), db.get(Item, m.found_item_id)
    v.keputusan_admin = "disetujui" if setuju else "ditolak"
    v.hasil = "cocok" if setuju else "tidak cocok"
    v.admin_id, v.diputuskan_pada = admin.id, datetime.now()
    if setuju:
        lost.status = found.status = "Dikembalikan"
    else:  # status kembali ke status asal (laporan M3, endpoint 15)
        lost.status, found.status = "Hilang", "Ditemukan"
    db.commit()
    return v


@router.post("/klaim/{vid}/setujui")
def setujui(vid: int, request: Request, lanjut: str = Form(""), admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    _putuskan(db, vid, admin, True)
    request.session["flash"] = "Pengembalian disetujui. Kontak penemu kini terbuka untuk pemilik."
    return RedirectResponse(_tujuan_lanjut(db, lanjut), status_code=303)


@router.post("/klaim/{vid}/tolak")
def tolak(vid: int, request: Request, lanjut: str = Form(""), admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    _putuskan(db, vid, admin, False)
    request.session["flash"] = "Klaim ditolak. Status barang dikembalikan ke status asal."
    return RedirectResponse(_tujuan_lanjut(db, lanjut), status_code=303)


@router.get("/laporan")
def semua_laporan(request: Request, q: str = "", jenis: str = "", status: str = "",
                  admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    stmt = select(Item, User).join(User, User.id == Item.user_id)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Item.nama.ilike(like), Item.deskripsi.ilike(like), User.nama.ilike(like), Item.lokasi.ilike(like)))
    if jenis:
        stmt = stmt.where(Item.jenis == jenis)
    if status:
        stmt = stmt.where(Item.status == status)
    rows = db.execute(stmt.order_by(Item.dibuat_pada.desc())).all()
    jumlah = {"semua": db.scalar(select(func.count(Item.id))),
              "hilang": db.scalar(select(func.count(Item.id)).where(Item.jenis == "hilang")),
              "temuan": db.scalar(select(func.count(Item.id)).where(Item.jenis == "temuan"))}
    return templates.TemplateResponse(request, "admin/laporan.html", {
        "user": admin, "rows": rows, "jumlah": jumlah, "f": {"q": q, "jenis": jenis, "status": status},
        "aktif": "Semua laporan", "flash": request.session.pop("flash", None)})


@router.post("/laporan/{item_id}/hapus")
def hapus_laporan(item_id: int, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    item = db.get(Item, item_id)
    if item is None:
        raise HTTPException(404, "Laporan tidak ditemukan.")
    mids = select(Match.id).where(or_(Match.lost_item_id == item.id, Match.found_item_id == item.id))
    db.execute(delete(Verification).where(Verification.match_id.in_(mids)))
    db.execute(delete(Match).where(or_(Match.lost_item_id == item.id, Match.found_item_id == item.id)))
    (UPLOAD_DIR / item.path_foto).unlink(missing_ok=True)
    db.delete(item)
    db.commit()
    request.session["flash"] = "Laporan dihapus."
    return RedirectResponse("/admin/laporan", status_code=303)


@router.get("/pengguna")
def pengguna(request: Request, q: str = "", admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    stmt = select(User, func.count(Item.id)).outerjoin(Item, Item.user_id == User.id).group_by(User.id)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(User.nama.ilike(like), User.email.ilike(like)))
    rows = db.execute(stmt.order_by(User.dibuat_pada)).all()
    semua = db.scalar(select(func.count(User.id)))
    aktif = db.scalar(select(func.count(User.id)).where(User.aktif.is_(True)))
    jumlah = {"semua": semua, "aktif": aktif, "nonaktif": semua - aktif}
    return templates.TemplateResponse(request, "admin/pengguna.html", {
        "user": admin, "rows": rows, "q": q, "jumlah": jumlah, "aktif": "Pengguna", "flash": request.session.pop("flash", None)})


@router.post("/pengguna/{uid}/nonaktif")
def nonaktif(uid: int, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    u = db.get(User, uid)
    if u is None or u.peran == "admin":
        raise HTTPException(400, "Akun admin tidak dapat dinonaktifkan.")
    u.aktif = not u.aktif  # tombol yang sama untuk menonaktifkan / mengaktifkan kembali
    db.commit()
    request.session["flash"] = f"Akun {u.nama} {'diaktifkan kembali' if u.aktif else 'dinonaktifkan'}."
    return RedirectResponse("/admin/pengguna", status_code=303)
