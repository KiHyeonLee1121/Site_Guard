"""CUDA Runtime calls for TensorRT on JetPack without PyCUDA."""

import ctypes


class CudaRuntime:
    def __init__(self, device):
        try:
            self.library = ctypes.CDLL("libcudart.so.10.2")
        except OSError:
            try:
                self.library = ctypes.CDLL("libcudart.so")
            except OSError as error:
                raise RuntimeError("TensorRT could not load the CUDA Runtime library (libcudart)") from error

        pointer, size, integer = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int
        self.library.cudaSetDevice.argtypes = [integer]
        self.library.cudaMalloc.argtypes = [ctypes.POINTER(pointer), size]
        self.library.cudaFree.argtypes = [pointer]
        self.library.cudaMemcpy.argtypes = [pointer, pointer, size, integer]
        self.library.cudaDeviceSynchronize.argtypes = []
        self.library.cudaGetErrorString.argtypes = [integer]
        self.library.cudaGetErrorString.restype = ctypes.c_char_p
        self._check("cudaSetDevice", device)
        # Initialize the primary context before TensorRT deserializes the engine.
        self._check("cudaFree", None)

    def _check(self, operation, *args):
        status = getattr(self.library, operation)(*args)
        if status:
            detail = self.library.cudaGetErrorString(status)
            message = detail.decode("utf-8", errors="replace") if detail else "unknown CUDA error"
            raise RuntimeError("{} failed ({}): {}".format(operation, status, message))

    def allocate(self, size):
        pointer = ctypes.c_void_p()
        self._check("cudaMalloc", ctypes.byref(pointer), size)
        return pointer.value

    def free(self, pointer):
        self._check("cudaFree", pointer)

    def upload(self, device, host):
        self._check("cudaMemcpy", device, host.ctypes.data, host.nbytes, 1)  # cudaMemcpyHostToDevice
        # CUDA 10.2 may return once a pageable input has been staged.
        self._check("cudaDeviceSynchronize")

    def download(self, host, device):
        self._check("cudaMemcpy", host.ctypes.data, device, host.nbytes, 2)  # cudaMemcpyDeviceToHost
