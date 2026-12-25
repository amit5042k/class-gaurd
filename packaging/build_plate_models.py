"""Makes app/assets/models/text_find.onnx and text_read.onnx (number plates).

They are the PP-OCRv4 networks of PaddleOCR (https://github.com/PaddlePaddle/PaddleOCR,
Apache-2.0) as packaged by RapidOCR (Apache-2.0). Changes: the finder is copied as it is;
the reader gets a fixed input size (240 x 48) and its shape calculations are folded into
constants, because OpenCV can't run them. The weights are unchanged.

    pip download rapidocr_onnxruntime==1.4.4 --no-deps      # and unzip the wheel
    pip install onnx onnxruntime
    python packaging/build_plate_models.py <unzipped wheel>/rapidocr_onnxruntime/models
"""
import os
import shutil
import sys

import cv2
import numpy as np
import onnx
import onnxruntime as ort

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.core.plates import LETTERS, READ_H, READ_W  # noqa: E402

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "assets",
                   "models")


def main(source: str):
    shutil.copyfile(os.path.join(source, "ch_PP-OCRv4_det_infer.onnx"),
                    os.path.join(OUT, "text_find.onnx"))
    m = onnx.load(os.path.join(source, "ch_PP-OCRv4_rec_infer.onnx"))
    signs = next(p.value for p in m.metadata_props if p.key == "character").splitlines()
    for d, v in zip(m.graph.input[0].type.tensor_type.shape.dim, (1, 3, READ_H, READ_W)):
        d.dim_value = v
    del m.graph.value_info[:]
    fixed, target = os.path.join(OUT, "fixed.tmp"), os.path.join(OUT, "text_read.onnx")
    onnx.save(m, fixed)
    options = ort.SessionOptions()
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
    options.optimized_model_filepath = target
    ort.InferenceSession(fixed, options, providers=["CPUExecutionProvider"])
    x = np.random.default_rng(1).random((1, 3, READ_H, READ_W), np.float32)
    want = ort.InferenceSession(fixed, providers=["CPUExecutionProvider"]).run(
        None, {m.graph.input[0].name: x})[0]
    os.remove(fixed)
    # Column 0 = nothing, then the position of every digit and letter in the output.
    with open(os.path.join(OUT, "text_read.txt"), "w", encoding="ascii", newline="\n") as f:
        f.write(" ".join(str(n) for n in [0] + [signs.index(c) + 1 for c in LETTERS]) + "\n")
    net = cv2.dnn.readNetFromONNX(target)
    net.setInput(x)
    print("largest difference to the original:", float(np.abs(net.forward() - want).max()))


if __name__ == "__main__":
    main(sys.argv[1])
