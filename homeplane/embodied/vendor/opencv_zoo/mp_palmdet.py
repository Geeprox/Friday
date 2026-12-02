# Friday 修改：使用 ONNX Runtime CPU 会话，按上游坐标顺序生成锚点。
# 上游来源与 Apache 2.0 许可证见本目录 NOTICE.md 和对应 LICENSE。
import cv2 as cv
import numpy as np

from ...onnx_vision import CpuNet
from .detection import Detector, anchor_grid


class MPPalmDet(Detector):
    landmark_count = 7
    clip_logits = False

    def __init__(self, modelPath, nmsThreshold=0.3, scoreThreshold=0.5, topK=5000, backendId=0, targetId=0):
        self.model_path = modelPath
        self.nms_threshold = nmsThreshold
        self.score_threshold = scoreThreshold
        self.topK = topK
        self.backend_id = backendId
        self.target_id = targetId

        self.input_size = np.array([192, 192]) # wh

        self.model = CpuNet(self.model_path)
        self.model.setPreferableBackend(self.backend_id)
        self.model.setPreferableTarget(self.target_id)

        self.anchors = self._load_anchors()

    def _preprocess(self, image):
        image, pad_bias = self._letterbox(image)
        image = cv.cvtColor(image, cv.COLOR_BGR2RGB)
        image = image.astype(np.float32) / 255.0 # norm
        return image[np.newaxis, :, :, :], pad_bias # hwc -> nhwc

    def _load_anchors(self):
        # 上游手掌模型保留有限小数精度，沿用轴坐标可逐位复原整个网格。
        fine = [
            0.02083333, 0.0625, 0.10416666, 0.14583333, 0.1875, 0.22916667,
            0.27083334, 0.3125, 0.35416666, 0.39583334, 0.4375, 0.47916666,
            0.5208333, 0.5625, 0.6041667, 0.6458333, 0.6875, 0.7291667,
            0.7708333, 0.8125, 0.8541667, 0.8958333, 0.9375, 0.9791667,
        ]
        coarse = [
            0.04166667, 0.125, 0.20833333, 0.29166666, 0.375, 0.45833334,
            0.5416667, 0.625, 0.7083333, 0.7916667, 0.875, 0.9583333,
        ]
        return np.concatenate((anchor_grid(fine, 2), anchor_grid(coarse, 6)))
