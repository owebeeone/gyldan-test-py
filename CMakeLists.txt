cmake_minimum_required(VERSION 3.25)
# GCI currently qualifies C++ toolchains. This bridge enables that qualification
# but compiles no extension: the packages themselves are pure Python wheels.
project(gyldan_test_py_checks LANGUAGES CXX)
find_package(Python3 3.12 REQUIRED COMPONENTS Interpreter)
enable_testing()
add_test(NAME python-packages-and-conformance
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tools/check.py"
            "${CMAKE_CURRENT_BINARY_DIR}/python-checks")
set_tests_properties(python-packages-and-conformance PROPERTIES TIMEOUT 600)
install(FILES README.md DESTINATION share/gyldan-test-py)
