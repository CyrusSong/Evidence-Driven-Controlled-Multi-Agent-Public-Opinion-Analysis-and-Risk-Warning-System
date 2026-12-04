"""Extract text regions from an explicitly uploaded evidence image."""

from hashlib import sha256
from io import BytesIO
from threading import Lock

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from PIL import Image, UnidentifiedImageError

MAX_BYTES = 4 * 1024 * 1024
MAX_PIXELS = 8_000_000
FORMATS = {"JPEG", "PNG", "WEBP"}


def create_ocr_router(resolve_identity) -> APIRouter:
    router = APIRouter(prefix="/api/workbench", tags=["evidence images"])
    engine = None
    lock = Lock()

    @router.post("/ocr")
    def recognize(file: UploadFile, _actor=Depends(resolve_identity)) -> dict:
        nonlocal engine
        body = file.file.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise HTTPException(status_code=413, detail="图片最大为 4 MiB")
        try:
            with Image.open(BytesIO(body)) as image:
                if image.format not in FORMATS:
                    raise HTTPException(status_code=422, detail="请上传 PNG、JPEG 或 WebP 图片")
                width, height = image.size
                if width * height > MAX_PIXELS:
                    raise HTTPException(status_code=413, detail="图片像素超过处理上限")
                image = image.convert("RGB")
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise HTTPException(status_code=422, detail="无法解码图片") from exc

        if not lock.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="正在处理另一张图片", headers={"Retry-After": "2"})
        try:
            try:
                import numpy as np
                from rapidocr_onnxruntime import RapidOCR
            except ImportError as exc:
                raise HTTPException(status_code=503, detail="当前部署未启用 OCR") from exc
            if engine is None:
                engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
            result, _ = engine(np.asarray(image)[:, :, ::-1].copy())
        finally:
            lock.release()
        return {
            "sha256": sha256(body).hexdigest(),
            "width": width,
            "height": height,
            "engine": "rapidocr-onnxruntime",
            "regions": [
                {"polygon": polygon, "text": text, "confidence": float(confidence)}
                for polygon, text, confidence in result or []
            ],
        }

    return router
