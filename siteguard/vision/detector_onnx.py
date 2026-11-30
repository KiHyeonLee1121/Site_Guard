"""CPU inference for fixed-size raw YOLO11 COCO ONNX exports."""

from pathlib import Path
from time import perf_counter

from .detector_base import Detector
from .detector_tensorrt import decode, letterbox


COCO_TARGETS = {0: "person", 16: "dog"}


class OnnxDetector(Detector):
    def __init__(self, config):
        model = Path(config["model"])
        if not model.is_file():
            raise ValueError("ONNX requires a local YOLO11 .onnx model file")
        if config["device"] != "cpu":
            raise ValueError("Use --device cpu for the ONNX CPU backend")
        try:
            import cv2
            import numpy as np
            import onnxruntime as ort
        except ImportError as error:
            raise RuntimeError("ONNX CPU inference requires OpenCV, NumPy and ONNX Runtime") from error

        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self.session = ort.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])
        inputs, outputs = self.session.get_inputs(), self.session.get_outputs()
        if len(inputs) != 1 or len(outputs) != 1:
            raise ValueError("Expected one input and one output for the raw YOLO11 ONNX model")
        size = config["input_size"]
        model_input, model_output = inputs[0], outputs[0]
        if tuple(model_input.shape) != (1, 3, size, size) or model_input.type != "tensor(float)":
            raise ValueError("ONNX input shape {} must match --input-size {} and use float32"
                             .format(model_input.shape, size))
        shape = model_output.shape
        if len(shape) != 3 or tuple(shape[:2]) != (1, 84) or model_output.type != "tensor(float)":
            raise ValueError("Expected a float32 raw YOLO11 COCO output with shape [1, 84, anchors]")

        self.cv2, self.np = cv2, np
        self.input_name, self.output_name = model_input.name, model_output.name
        self.size, self.confidence = size, config["confidence"]
        self.timing = {}

    def detect(self, frame):
        start = perf_counter()
        rgb, transform = letterbox(self.cv2, frame.image, self.size, self.size)
        image = self.np.ascontiguousarray(rgb.transpose(2, 0, 1)[None], dtype=self.np.float32)
        image /= 255.0
        prepared = perf_counter()
        predictions = self.session.run([self.output_name], {self.input_name: image})[0][0]
        done = perf_counter()
        detections = decode(self.cv2, self.np, frame, predictions, COCO_TARGETS, self.confidence, transform)
        self.timing = {"preprocess_ms": (prepared - start) * 1000, "inference_ms": (done - prepared) * 1000,
                       "postprocess_ms": (perf_counter() - done) * 1000}
        return detections
