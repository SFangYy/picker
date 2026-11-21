 .PHONY: default
default:
	@cp python/example.py ${TARGET}/../example.py
	@cp python/cmake/${SIMULATOR}.cmake ${TARGET}/dut.cmake
	@cp python/CMakeLists.txt ${TARGET}/CMakeLists.txt
	@cp python/Makefile ${TARGET}/Makefile
	@cp python/dut.i ${TARGET}/dut.i
	@cp python/dut.py ${TARGET}/__init__.py
	@cp python/sby_runner.py ${TARGET}/
{% if __HAS_FORMAL__ %}	@python3 python/formal/build_formal.py "${PROJECT}" "${TARGET}"
	@cp python/formal/formal.py python/formal/formalmc.py python/formal/sby.py python/formal/scenario.py python/formal/python_checks.py python/formal/register_index.py python/formal/register_history.py python/formal/simulation_history.py python/formal/failure_report.py python/formal/pytest_plugin.py "${TARGET}/"
{% else if __HAS_SVA__ %}	@python3 python/formal/build_formal.py "${PROJECT}" "${TARGET}" --sva
{% endif %}	@cd ${TARGET} && make
