import os

# ONNX Runtime's official builds upload usage events to Microsoft by default. A payment service shouldn't,
# and the upload thread could crash Python on exit. This must be set before onnxruntime is imported.
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
