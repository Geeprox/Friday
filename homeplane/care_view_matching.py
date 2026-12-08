"""用同一实体区域的局部特征核对两个镜头的证据画面。"""

import math

import cv2
import numpy as np


def _picture(jpeg):
    decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if decoded is None or min(decoded.shape) < 64:
        return None
    if max(decoded.shape) > 720:
        height, width = decoded.shape
        scale = 720 / max(height, width)
        decoded = cv2.resize(decoded, (round(width * scale), round(height * scale)), interpolation=cv2.INTER_AREA)
    return decoded


def _box_pixels(image, box):
    left, top, right, bottom = np.array(box) * np.array(image.shape[::-1] * 2)
    return np.float32([[left, top], [right, top], [right, bottom], [left, bottom]])


def _quality(jpeg, box):
    image = _picture(jpeg)
    if image is None:
        return 0
    left, top = _box_pixels(image, box)[0].astype(int)
    right, bottom = _box_pixels(image, box)[2].astype(int)
    region = image[top:bottom, left:right]
    if min(region.shape) < 4:
        return 0
    standardized = cv2.resize(region, (128, 128), interpolation=cv2.INTER_AREA)
    clarity = min(1., math.log1p(cv2.Laplacian(standardized, cv2.CV_64F).var()) / 7)
    return round(math.sqrt(region.size) * clarity)


def _features(detector, image, box):
    mask = np.zeros_like(image)
    cv2.fillConvexPoly(mask, box.round().astype(np.int32), 255)
    points, descriptors = detector.detectAndCompute(image, mask)
    return np.float32([point.pt for point in points]), descriptors


def _paired(matcher, first, second):
    return {near.queryIdx: near.trainIdx for pair in matcher.knnMatch(first, second, k=2)
            if len(pair) == 2 for near, alternative in [pair]
            if near.distance <= 50 and near.distance < .74 * alternative.distance}


def _same_region(first_jpeg, first_scope, second_jpeg, second_scope):
    """要求可复核的局部几何对应，颜色或相似布置不足以合并事件。"""
    first, second = _picture(first_jpeg), _picture(second_jpeg)
    if first is None or second is None:
        return False
    first_outline = _box_pixels(first, first_scope["box"])
    second_outline = _box_pixels(second, second_scope["box"])
    detector = cv2.ORB_create(nfeatures=1200, edgeThreshold=12, fastThreshold=12)
    p, a = _features(detector, first, first_outline)
    q, b = _features(detector, second, second_outline)
    if a is None or b is None or min(len(a), len(b)) < 16:
        return False
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    forward, reverse = _paired(matcher, a, b), _paired(matcher, b, a)
    matches = [(i, j) for i, j in forward.items() if reverse.get(j) == i]
    if len(matches) < 16:
        return False
    source, target = p[[i for i, _ in matches]], q[[j for _, j in matches]]
    transform, inliers = cv2.findHomography(source, target, cv2.RANSAC, 3.)
    if transform is None or inliers is None or not np.isfinite(transform).all():
        return False
    accepted = inliers.ravel().astype(bool)
    if accepted.sum() < max(14, len(matches) * .65):
        return False
    for points, outline in ((source, first_outline), (target, second_outline)):
        if cv2.contourArea(cv2.convexHull(points[accepted])) < .07 * cv2.contourArea(outline):
            return False
    mapped = cv2.perspectiveTransform(first_outline.reshape(-1, 1, 2), transform).reshape(-1, 2)
    if not np.isfinite(mapped).all() or not cv2.isContourConvex(mapped):
        return False
    area = cv2.contourArea(mapped)
    overlap, _ = cv2.intersectConvexConvex(mapped, second_outline)
    union = area + cv2.contourArea(second_outline) - overlap
    if union <= 0 or overlap / union < .46:
        return False
    # 两个动作点也要投影到同一位置，避免同一张桌面相邻位置的操作共用一个告警。
    source_point = np.float32(first_scope["point"]) * np.float32(first.shape[::-1])
    target_point = np.float32(second_scope["point"]) * np.float32(second.shape[::-1])
    mapped_point = cv2.perspectiveTransform(source_point.reshape(1, 1, 2), transform).ravel()
    scale = min(np.linalg.norm(second_outline[2] - second_outline[1]),
                np.linalg.norm(second_outline[1] - second_outline[0]))
    return bool(np.isfinite(mapped_point).all() and np.linalg.norm(mapped_point - target_point) <= .25 * scale)


def compare_care_views(jpeg, scope, candidates):
    """局部解码或特征提取失败时，让当前视角照常独立留证。"""
    try:
        quality = _quality(jpeg, scope["box"])
    except (cv2.error, ValueError):
        return 0, []
    matched = []
    for identifier, other_scope, other_jpeg in candidates:
        try:
            if _same_region(jpeg, scope, other_jpeg, other_scope):
                matched.append(identifier)
        except (cv2.error, ValueError):
            continue
    return quality, matched
