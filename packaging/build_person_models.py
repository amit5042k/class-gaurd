"""Rebuilds app/assets/models/people.onnx: MoveNet MultiPose Lightning 1 (Google, Apache-2.0),
from the TensorFlow.js files in the npm package @vladmandic/human-models (MIT):

    npm pack @vladmandic/human-models@3.0.4      (unpack: package/models/)
    pip install onnx onnxruntime
    python packaging/build_person_models.py <package/models>

The weights are unchanged (16-bit there, 32-bit here). The input is fixed to 512 x 288. The
last steps, which allow six people at most, are left out: app/core/people_finder.py does them.
"""
import base64
import json
import os
import sys

import cv2
import numpy as np
import onnx
import onnxruntime as ort
from onnx import TensorProto, helper, numpy_helper

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "assets",
                   "models", "people.onnx")
SHAPE = (1, 3, 288, 512)
TO_CHW, TO_HWC = [0, 3, 1, 2], [0, 2, 3, 1]


def load(folder: str, name: str):
    with open(os.path.join(folder, name + ".json"), encoding="utf-8") as f:
        d = json.load(f)
    with open(os.path.join(folder, name + ".bin"), "rb") as f:
        raw = f.read()
    weights, at = {}, 0
    for w in d["weightsManifest"][0]["weights"]:
        kind = np.float16 if w.get("quantization", {}).get("dtype") == "float16" else \
            {"int32": np.int32, "float32": np.float32}[w["dtype"]]
        n = int(np.prod(w["shape"])) if w["shape"] else 1
        a = np.frombuffer(raw, kind, n, at).reshape(w["shape"])
        weights[w["name"]] = a.astype(np.float32) if kind == np.float16 else a.copy()
        at += n * a.itemsize
    return d["modelTopology"]["node"], weights


class Converter:
    """Translates a TensorFlow graph (layout: height, width, channels) node by node."""

    def __init__(self, nodes, weights):
        self.by_name = {n["name"]: n for n in nodes}
        self.const = dict(weights)
        self.nodes, self.init, self.done, self.count = [], [], {}, 0

    def add(self, op, inputs, **attrs):
        self.count += 1
        name = f"t{self.count}"
        self.nodes.append(helper.make_node(op, inputs, [name], **attrs))
        return name

    def weight(self, a):
        self.count += 1
        name = f"w{self.count}"
        self.init.append(numpy_helper.from_array(np.asarray(a), name))
        return name

    def get(self, name: str) -> str:
        if name not in self.done:
            n = self.by_name[name]
            self.done[name] = getattr(self, "op_" + n["op"].strip("_"))(n)
        return self.done[name]

    @staticmethod
    def attr(n, key):
        a = n["attr"].get(key) or {}
        if "list" in a:
            return [int(i) for i in a["list"]["i"]] if "i" in a["list"] else \
                [base64.b64decode(s).decode() for s in a["list"].get("s", [])]
        return base64.b64decode(a["s"]).decode() if "s" in a else a.get("b")

    def _conv(self, n, depthwise: bool):
        w = self.const[n["input"][1]]
        if depthwise:
            h, wide, c, m = w.shape
            w, group = w.transpose(2, 3, 0, 1).reshape(c * m, 1, h, wide), c
        else:
            w, group = w.transpose(3, 2, 0, 1), 1
        x = self.add("Transpose", [self.get(n["input"][0])], perm=TO_CHW)
        inputs, fused = [x, self.weight(w)], self.attr(n, "fused_ops") or []
        if "BiasAdd" in fused:
            inputs.append(self.weight(self.const[n["input"][2]]))
        x = self.add("Conv", inputs, strides=self.attr(n, "strides")[1:3], group=group,
                     auto_pad="SAME_UPPER" if self.attr(n, "padding") == "SAME" else "VALID")
        if "Relu6" in fused:
            x = self.add("Clip", [x, self.weight(np.float32(0)), self.weight(np.float32(6))])
        elif "Relu" in fused:
            x = self.add("Relu", [x])
        return self.add("Transpose", [x], perm=TO_HWC)

    def op_FusedConv2D(self, n):
        return self._conv(n, False)

    def op_DepthwiseConv2dNative(self, n):
        return self._conv(n, True)

    op_FusedDepthwiseConv2dNative = op_DepthwiseConv2dNative

    def op_AddV2(self, n):
        return self.add("Add", [self.get(i) for i in n["input"]])

    def op_Sigmoid(self, n):
        return self.add("Sigmoid", [self.get(n["input"][0])])

    def op_ResizeBilinear(self, n):                      # always doubles the size here
        assert self.attr(n, "half_pixel_centers") and not self.attr(n, "align_corners")
        x = self.add("Transpose", [self.get(n["input"][0])], perm=TO_CHW)
        x = self.add("Resize", [x, "", self.weight(np.array([1, 1, 2, 2], np.float32))],
                     mode="linear", coordinate_transformation_mode="half_pixel")
        return self.add("Transpose", [x], perm=TO_HWC)

    def save(self, path: str, start: str, outputs: dict):
        self.done[start] = self.add("Transpose", ["image"], perm=TO_HWC)
        for name, ref in outputs.items():
            self.nodes.append(helper.make_node("Identity", [self.get(ref)], [name]))
        graph = helper.make_graph(
            self.nodes, "people",
            [helper.make_tensor_value_info("image", TensorProto.FLOAT, SHAPE)],
            [helper.make_tensor_value_info(n, TensorProto.FLOAT, None) for n in outputs],
            self.init)
        onnx.save(helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)],
                                    ir_version=8), path)


def main(folder: str):
    raw, top = OUT + ".tmp", "StatefulPartitionedCall/"
    Converter(*load(folder, "movenet-multipose")).save(raw, top + "sub_1", {
        "center": top + "Sigmoid", "joints": top + "Sigmoid_1",
        "places": top + "kpt_regress_0/conv2d_8/BiasAdd",
        "offsets": top + "kpt_offset_0/conv2d_9/BiasAdd",
        "size": top + "box_scale_0/conv2d_5/BiasAdd",
        "shift": top + "box_offset_0/conv2d_6/BiasAdd"})
    options = ort.SessionOptions()                       # joins the many Transpose steps
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
    options.optimized_model_filepath = OUT
    s = ort.InferenceSession(raw, options, providers=["CPUExecutionProvider"])
    x = np.random.default_rng(2).random(SHAPE, np.float32) * 2 - 1
    want = s.run(None, {"image": x})
    net = cv2.dnn.readNetFromONNX(OUT)
    net.setInput(x)
    got = net.forward([o.name for o in s.get_outputs()])
    print(os.path.getsize(OUT), "bytes; largest difference OpenCV - onnxruntime:",
          max(float(np.abs(a.reshape(b.shape) - b).max()) for a, b in zip(got, want)))
    os.remove(raw)


if __name__ == "__main__":
    main(sys.argv[1])
