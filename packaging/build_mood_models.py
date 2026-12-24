"""Rebuilds app/assets/models/*.onnx from the packages they come from.

Not needed to build or run ClassGuard; kept so the files can be reproduced:

    npm pack @vladmandic/face-api@1.7.15      (unpack: package/model/)
    pip download --no-deps fer==25.10.3       (unzip:  fer/data/emotion_model.hdf5)
    pip install onnx h5py
    python packaging/build_mood_models.py <package/model> <emotion_model.hdf5> app/assets/models
"""
import json
import math
import os
import sys

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper


class Graph:
    def __init__(self):
        self.nodes, self.weights, self.count = [], [], 0

    def name(self):
        self.count += 1
        return f"t{self.count}"

    def weight(self, a):
        n = self.name()
        self.weights.append(numpy_helper.from_array(
            np.ascontiguousarray(np.asarray(a, np.float32)), n))
        return n

    def op(self, kind, *inputs, **attrs):
        out = self.name()
        self.nodes.append(helper.make_node(kind, list(inputs), [out], **attrs))
        return out

    def conv(self, x, kernel, bias=None, stride=1, pads=(0, 0), groups=1):
        """kernel in TensorFlow order (height, width, in, out)."""
        k = kernel.shape[0]
        inputs = [x, self.weight(kernel.transpose(3, 2, 0, 1))]
        if bias is not None:
            inputs.append(self.weight(bias))
        return self.op("Conv", *inputs, kernel_shape=[k, k], strides=[stride] * 2,
                       pads=[pads[0], pads[0], pads[1], pads[1]], group=groups)

    def separable(self, x, depthwise, pointwise, bias=None, stride=1, pads=(0, 0)):
        channels = depthwise.shape[2]
        x = self.conv(x, depthwise.transpose(0, 1, 3, 2), None, stride, pads, channels)
        return self.conv(x, pointwise, bias)

    def save(self, output, shape, path, credit):
        g = helper.make_graph(
            self.nodes, "mood", [helper.make_tensor_value_info("input", TensorProto.FLOAT, shape)],
            [helper.make_tensor_value_info(output, TensorProto.FLOAT, [1, 7])], self.weights)
        m = helper.make_model(g, opset_imports=[helper.make_opsetid("", 13)],
                              producer_name="ClassGuard", doc_string=credit)
        m.ir_version = 8
        onnx.checker.check_model(m)
        onnx.save(m, path)
        print(f"{path}: {os.path.getsize(path)} bytes")


def same(size, kernel, stride):
    """TensorFlow "same" padding: ((before, after), output size)."""
    out = math.ceil(size / stride)
    total = max((out - 1) * stride + kernel - size, 0)
    return (total // 2, total - total // 2), out


def dense(model_dir, path):
    """face-api.js expression network. Its weights are stored in 8 bits and
    expanded on loading, as the original does."""
    with open(os.path.join(model_dir, "face_expression_model-weights_manifest.json")) as f:
        manifest = json.load(f)[0]
    with open(os.path.join(model_dir, "face_expression_model.bin"), "rb") as f:
        raw = f.read()
    w, at = {}, 0
    for item in manifest["weights"]:
        n, q = int(np.prod(item["shape"])), item.get("quantization")
        if q:
            a = np.frombuffer(raw, np.uint8, n, at).astype(np.float32) * q["scale"] + q["min"]
            at += n
        else:
            a = np.frombuffer(raw, np.float32, n, at)
            at += 4 * n
        w[item["name"]] = a.reshape(item["shape"])
    assert at == len(raw)

    g = Graph()

    def sep(x, key, stride, size):
        return g.separable(x, w[key + "/depthwise_filter"], w[key + "/pointwise_filter"],
                           w[key + "/bias"], stride, same(size, 3, stride)[0])
    x, size = "input", 112
    for block in range(4):
        b = f"dense{block}"
        pads, half = same(size, 3, 2)
        first = g.conv(x, w[b + "/conv0/filters"], w[b + "/conv0/bias"], 2, pads) if block == 0 \
            else sep(x, b + "/conv0", 2, size)
        total, size = g.op("Relu", first), half
        for conv in ("conv1", "conv2", "conv3"):
            step = sep(total if conv == "conv1" else g.op("Relu", total), f"{b}/{conv}", 1, size)
            total = g.op("Add", total, step)
        x = g.op("Relu", total)
    x = g.op("Flatten", g.op("AveragePool", x, kernel_shape=[7, 7], strides=[2, 2]), axis=1)
    x = g.op("Gemm", x, g.weight(w["fc/weights"].T), g.weight(w["fc/bias"]), transB=1)
    g.save(g.op("Softmax", x, axis=1), [1, 3, 112, 112], path,
           "face-api.js face expression model, MIT, (c) Vincent Muehler, Vladimir Mandic")


def xception(h5_path, path):
    """mini-Xception trained on FER2013 (Keras file) -> ONNX."""
    import h5py
    f = h5py.File(h5_path, "r")
    cfg = f.attrs["model_config"]
    layers = json.loads(cfg if isinstance(cfg, str) else cfg.decode())["config"]["layers"]

    def weights(layer):
        group = f["model_weights"][layer]
        return [np.array(group[k if isinstance(k, str) else k.decode()])
                for k in group.attrs["weight_names"]]
    g, out, sizes = Graph(), {}, {}
    for layer in layers:
        name, c, kind = layer["name"], layer["config"], layer["class_name"]
        inputs = [i[0] for i in layer["inbound_nodes"][0]] if layer["inbound_nodes"] else []
        if kind == "InputLayer":
            out[name], sizes[name] = "input", c["batch_input_shape"][1]
            continue
        x, size = out[inputs[0]], sizes[inputs[0]]
        if kind in ("Conv2D", "SeparableConv2D"):
            k, s = c["kernel_size"][0], c["strides"][0]
            pads, new = same(size, k, s) if c["padding"] == "same" else ((0, 0), (size - k) // s + 1)
            w = weights(name)
            bias = w[-1] if c["use_bias"] else None
            assert c["activation"] in (None, "linear")
            x = g.conv(x, w[0], bias, s, pads) if kind == "Conv2D" else \
                g.separable(x, w[0], w[1], bias, s, pads)
            size = new
        elif kind == "BatchNormalization":
            w = weights(name)
            gamma = w.pop(0) if c["scale"] else np.ones_like(w[-1])
            beta = w.pop(0) if c["center"] else np.zeros_like(w[-1])
            x = g.op("BatchNormalization", x, *(g.weight(v) for v in (gamma, beta, *w)),
                     epsilon=c["epsilon"])
        elif kind == "Activation":
            x = g.op("Relu", x) if c["activation"] == "relu" else g.op("Softmax", x, axis=1)
        elif kind == "MaxPooling2D":
            k, s = c["pool_size"][0], c["strides"][0]
            pads, size = same(size, k, s)
            x = g.op("MaxPool", x, kernel_shape=[k, k], strides=[s, s],
                     pads=[pads[0], pads[0], pads[1], pads[1]])
        elif kind == "Add":
            x = g.op("Add", *(out[i] for i in inputs))
        elif kind == "GlobalAveragePooling2D":
            x = g.op("Flatten", g.op("GlobalAveragePool", x), axis=1)
        else:
            raise SystemExit(f"unexpected layer {kind}")
        out[name], sizes[name] = x, size
    g.save(out[layers[-1]["name"]], [1, 1, 64, 64], path,
           "mini-Xception (FER2013), MIT, (c) Octavio Arriaga, Justin Shenk (fer)")


if __name__ == "__main__":
    api_dir, h5_file, target = sys.argv[1:4]
    os.makedirs(target, exist_ok=True)
    dense(api_dir, os.path.join(target, "mood_dense.onnx"))
    xception(h5_file, os.path.join(target, "mood_xception.onnx"))
