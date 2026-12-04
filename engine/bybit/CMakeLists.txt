pkg_check_modules(CURL REQUIRED IMPORTED_TARGET libcurl>=7.85)
find_package(OpenSSL REQUIRED COMPONENTS Crypto)

add_library(arb_bybit STATIC rest.cpp http.cpp order_transport.cpp signing.cpp public_stream.cpp private_stream.cpp stream_socket.cpp)
target_include_directories(arb_bybit PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(arb_bybit PUBLIC stat_arb_lib PRIVATE OpenSSL::Crypto PkgConfig::CURL)

add_executable(bybit_testnet probe.cpp)
target_link_libraries(bybit_testnet PRIVATE arb_bybit PkgConfig::CURL)
