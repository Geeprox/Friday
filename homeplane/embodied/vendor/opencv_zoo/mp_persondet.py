# Friday 修改：使用 ONNX Runtime CPU 会话，按上游坐标顺序生成锚点。
# 上游来源与 Apache 2.0 许可证见本目录 NOTICE.md 和对应 LICENSE。
import cv2 as cv
import numpy as np

from ...onnx_vision import CpuNet
from .detection import Detector, anchor_grid

# 摄像头的 8 位像素只取 256 个值。按模型原算式构造表，保留逐位相同的 float32 归一化结果。
_NORMALIZED_BYTES = (np.arange(256, dtype=np.float32) / 255.0 - 0.5) * 2


class MPPersonDet(Detector):
    landmark_count = 4
    clip_logits = True

    def __init__(self, modelPath, nmsThreshold=0.3, scoreThreshold=0.5, topK=5000, backendId=0, targetId=0):
        self.model_path = modelPath
        self.nms_threshold = nmsThreshold
        self.score_threshold = scoreThreshold
        self.topK = topK
        self.backend_id = backendId
        self.target_id = targetId

        self.input_size = np.array([224, 224]) # wh

        self.model = CpuNet(self.model_path)
        self.model.setPreferableBackend(self.backend_id)
        self.model.setPreferableTarget(self.target_id)

        self.anchors = self._load_anchors()

    def _preprocess(self, image):
        image = cv.cvtColor(image, cv.COLOR_BGR2RGB)
        if image.dtype == np.uint8:
            image = cv.LUT(image, _NORMALIZED_BYTES)
        else:
            image = (image.astype(np.float32) / 255.0 - 0.5) * 2
        image, pad_bias = self._letterbox(image)

        blob = np.transpose(image, [2, 0, 1])
        return blob[np.newaxis, :, :, :], pad_bias # chw -> nchw

    def _load_anchors(self):
        layers = []
        for side, repeats in ((28, 2), (14, 2), (7, 6)):
            centers = (np.arange(side) + 0.5) / side
            layers.append(anchor_grid(centers, repeats))
        return np.concatenate(layers)
