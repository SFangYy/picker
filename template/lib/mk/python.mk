 .PHONY: default
default:
	@cp python/example.py ${TARGET}/../example.py
	@cp python/cmake/${SIMULATOR}.cmake ${TARGET}/dut.cmake
	@cp python/CMakeLists.txt ${TARGET}/CMakeLists.txt
	@cp python/Makefile ${TARGET}/Makefile
	@cp python/dut.i ${TARGET}/dut.i
	@cp python/dut.py ${TARGET}/__init__.py
{% if not __HAS_UCLEAN__ %}	@cp python/sby_runner.py ${TARGET}/
{% endif %}{% if __HAS_UCLEAN__ %}	@python3 python/uclean_export.py --build-config mk/uclean-build.config --out "${TARGET}"
	@cp python/uclean_package.py "${TARGET}/"
	@echo 'from . import uclean_package' >> "${TARGET}/__init__.py"
	@cd "${TARGET}" && make compile && make clean
{% else if __HAS_FORMAL__ %}	@python3 python/formal/export/build_formal.py "${PROJECT}" "${TARGET}" --clock="{{__FORMAL_CLOCK__}}"
	@for module in python/formal/*.py; do [ "$$module" = python/formal/uclean_package.py ] || cp "$$module" "${TARGET}/" || exit; done
{% else if __HAS_SVA__ %}	@python3 python/formal/export/build_formal.py "${PROJECT}" "${TARGET}" --sva
{% endif %}{% if not __HAS_UCLEAN__ %}	@cd ${TARGET} && make
{% endif %}
