"""跟随选框和外观匹配共用的单帧读取，不加载识别模型。"""

import base64


def follow_jpeg(sample):
    jpeg = sample.get('_follow_jpeg')
    encoded = sample.get('frame')
    if jpeg is None and isinstance(encoded, str) and len(encoded) <= 2_666_668:
        try:
            jpeg = base64.b64decode(encoded, validate=True)
        except ValueError:
            return None
    return jpeg if isinstance(jpeg, bytes) and 0 < len(jpeg) <= 2_000_000 else None
