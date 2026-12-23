#include <pybind11/pybind11.h>
#include <string>
#include "bis.h"

namespace py = pybind11;
PYBIND11_MODULE(bis, m) {
        py::class_<BisCuda>(m, "BisCuda")
        .def(py::init<const std::string&>(), py::arg("map_file") = "heavy3a.bin")
        .def("ValidNoncesAvailable", &BisCuda::ValidNoncesAvailable)
        .def("ValidNoncesGet", &BisCuda::ValidNoncesGet)
        .def("Update", &BisCuda::Update, py::arg("address"), py::arg("blockhash"), py::arg("condition"),
                py::arg("new_pow") = false, py::arg("cb_prefix") = "")
        .def("GetNumerOfHashesSinceLastCall", &BisCuda::GetNumerOfHashesSinceLastCall);
}
