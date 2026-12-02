"""OpenCV Zoo 手掌与人体检测器共用的锚点、缩放与框解码。

上游来源及 Apache 2.0 许可证见本目录 NOTICE.md 和检测器 LICENSE。
"""

import cv2 as cv
import numpy as np


def anchor_grid(centers, repeats):
    """按模型输出的行、列、格内候选顺序排列 (x, y)。"""
    axis = np.asarray(centers, dtype=np.float32)
    side = len(axis)
    grid = np.empty((side, side, repeats, 2), dtype=np.float32)
    grid[..., 0] = axis[None, :, None]
    grid[..., 1] = axis[:, None, None]
    return grid.reshape(-1, 2)


class Detector:
    @property
    def name(self):
        return self.__class__.__name__

    def setBackendAndTarget(self, backendId, targetId):
        self.backend_id = backendId
        self.target_id = targetId
        self.model.setPreferableBackend(backendId)
        self.model.setPreferableTarget(targetId)

    def _letterbox(self, image):
        pad = np.zeros(2)
        ratio = min(self.input_size / image.shape[:2])
        if image.shape[:2] != tuple(self.input_size):
            height, width = (np.array(image.shape[:2]) * ratio).astype(np.int32)
            image = cv.resize(image, (width, height))
            pad_h, pad_w = self.input_size - (height, width)
            left, top = pad_w // 2, pad_h // 2
            pad[:] = left, top
            image = cv.copyMakeBorder(image, top, pad_h - top, left, pad_w - left,
                                      cv.BORDER_CONSTANT, None, (0, 0, 0))
        return image, (pad / ratio).astype(np.int32)

    def infer(self, image):
        height, width = image.shape[:2]
        blob, pad = self._preprocess(image)
        self.model.setInput(blob)
        outputs = self.model.forward(self.model.getUnconnectedOutLayersNames())
        return self._postprocess(outputs, np.array([width, height]), pad)

    def _postprocess(self, output_blob, original_shape, pad_bias):
        deltas = output_blob[0][0]
        logits = output_blob[1][0, :, 0].astype(np.float64)
        if self.clip_logits:
            np.clip(logits, -100, 100, out=logits)
        scores = 1 / (1 + np.exp(-logits))
        if len(deltas) != len(self.anchors) or len(scores) != len(self.anchors):
            raise ValueError("detection_anchor_count_mismatch")
        # OpenCV 以 float32 比较得分和阈值。保留原序可维持同分候选的 NMS 排序。
        candidates = np.flatnonzero(scores.astype(np.float32) > np.float32(self.score_threshold))
        scale = max(original_shape)
        centers = deltas[candidates, :2] / self.input_size
        halves = deltas[candidates, 2:4] / self.input_size / 2
        anchors = self.anchors[candidates]
        lo = (centers - halves + anchors) * scale - pad_bias
        hi = (centers + halves + anchors) * scale - pad_bias
        nms_boxes = np.concatenate((lo, hi - lo), axis=1)
        kept = cv.dnn.NMSBoxes(nms_boxes, scores[candidates], self.score_threshold,
                               self.nms_threshold, top_k=self.topK)
        if len(kept) == 0:
            return np.empty((0, 5 + 2 * self.landmark_count))
        indices = candidates[kept]
        landmarks = deltas[indices, 4:].reshape(-1, self.landmark_count, 2) / self.input_size
        landmarks += self.anchors[indices, None, :]
        landmarks *= scale
        landmarks -= pad_bias
        return np.column_stack((lo[kept], hi[kept], landmarks.reshape(len(kept), -1), scores[indices]))
