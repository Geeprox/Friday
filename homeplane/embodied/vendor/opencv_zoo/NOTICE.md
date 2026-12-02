# OpenCV Zoo 预处理与后处理

来源：https://github.com/opencv/opencv_zoo/tree/48b10fa505aeb51fbd127fc60a5c660040e823b7/models

四个模型的 Python 适配器基于上游代码，使用 CPU 会话并修正了 NMS 的 xywh 输入，分别遵循旁边的 Apache 2.0 LICENSE。手掌和人体检测共用的缩放及框解码位于 `detection.py`，沿用这两个检测器的许可证。锚点按固定版本的坐标精度和原顺序展开。解码器按 OpenCV 的分数阈值筛选候选，再还原框和关键点。人体模型按原有 float32 公式一次计算 256 种字节像素的值，逐帧查表归一化。

Friday 的 ONNX Runtime 适配在包外实现。模型权重另行准备。
