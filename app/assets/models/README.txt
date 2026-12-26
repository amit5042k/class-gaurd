People: people.onnx is MoveNet MultiPose Lightning 1 (https://tfhub.dev/google/movenet,
Copyright Google, Apache License 2.0; the text of the licence is in LICENSE-Apache-2.0.txt),
taken from the npm package @vladmandic/human-models 3.0.4 (MIT). Changed: fixed input size,
without the last steps; the weights are the same. See packaging/build_person_models.py.

----------------------------------------------------------------------------

Number plates: text_find.onnx and text_read.onnx are the PP-OCRv4 networks of PaddleOCR
(https://github.com/PaddlePaddle/PaddleOCR, Copyright PaddlePaddle Authors, Apache License
2.0, see LICENSE-Apache-2.0.txt) as packaged by RapidOCR (https://github.com/RapidAI/RapidOCR,
Apache License 2.0). text_find.onnx is unchanged. text_read.onnx was changed: fixed input size,
shape calculations folded into constants; the weights are the same. text_read.txt lists where
digits and letters are in its answer. See packaging/build_plate_models.py.

----------------------------------------------------------------------------

Networks that read facial expressions (used by app/core/expression_engine.py).
Rebuild them with packaging/build_mood_models.py.

mood_dense.onnx
    Face expression model of face-api.js, as distributed in the npm package
    @vladmandic/face-api 1.7.15. MIT License.
    Copyright (c) 2018 Vincent Mühler
    Copyright (c) Vladimir Mandic

mood_xception.onnx
    mini-Xception trained on FER2013, from https://github.com/oarriaga/face_classification,
    as distributed in the Python package fer 25.10.3. MIT License.
    Copyright (c) 2017 Octavio Arriaga
    Copyright (c) 2018 Justin Shenk

MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
