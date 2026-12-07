# -*- coding: utf-8 -*-
"""精简验证码识别：onnxruntime + common_old.onnx + 内置字符集。

不依赖 ddddocr / opencv —— 那套东西解压 300MB+，这里只要 ~70MB
（onnxruntime + numpy + Pillow + 13MB 模型）。

用法：
    from ocr_mini import OcrMini
    ocr = OcrMini()
    print(ocr.classify(png_bytes))
"""

import os

_BASE = os.path.dirname(os.path.abspath(__file__))
_MODEL = os.path.join(_BASE, "_ocr_model.onnx")


class OcrMini:
    def __init__(self, model_path=None):
        import onnxruntime
        from _ocr_charset import CHARSET_OLD
        self.charset = CHARSET_OLD
        onnxruntime.set_default_logger_severity(3)
        self.sess = onnxruntime.InferenceSession(
            model_path or _MODEL, providers=["CPUExecutionProvider"])
        self.input_name = self.sess.get_inputs()[0].name

    def classify(self, img_bytes):
        """识别 4 位左右的数字/字母验证码，返回字符串。"""
        import io
        import numpy as np
        from PIL import Image

        img = Image.open(io.BytesIO(img_bytes))
        if img.mode != "RGB":
            img = img.convert("RGB")
        # 模型要求高 64，宽度按比例（默认模型预处理逻辑）
        h = 64
        w = max(1, int(img.size[0] * (h / max(1, img.size[1]))))
        img = img.resize((w, h), Image.BILINEAR).convert("L")
        arr = np.array(img).astype(np.float32) / 255.0
        arr = np.expand_dims(arr, axis=0)      # CHW
        arr = np.expand_dims(arr, axis=0)      # NCHW
        out = self.sess.run(None, {self.input_name: arr})[0]
        return self._decode(out)

    def _decode(self, out):
        import numpy as np
        # 兼容 (T,1,C) / (1,T,C)
        if out.ndim == 3:
            if out.shape[1] == 1:
                idxs = np.argmax(out[:, 0, :], axis=1)
            else:
                idxs = np.argmax(out[0, :, :], axis=1)
        else:
            idxs = np.argmax(out, axis=-1)
            if np.ndim(idxs) == 0:
                idxs = [int(idxs)]
        # CTC：去连续重复 + 去 blank(0)
        chars = []
        prev = None
        for i in idxs:
            i = int(i)
            if i != prev and i != 0:
                if 0 <= i < len(self.charset):
                    chars.append(self.charset[i])
            prev = i
        return "".join(chars)


_inst = None


def get_ocr():
    """惰性单例（首次加载模型约 1 秒）。"""
    global _inst
    if _inst is None:
        _inst = OcrMini()
    return _inst


if __name__ == "__main__":
    import io
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (140, 44), "white")
    d = ImageDraw.Draw(img)
    d.text((12, 12), "A7X9", fill="black")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    print("识别:", repr(get_ocr().classify(buf.getvalue())))
