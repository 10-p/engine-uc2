#=============================================================================
# UC2GL4Drv - the native OpenGL 4.1 / OpenGL ES 3.0 / WebGL 2 binding of UC2GLDrv: UC2GL4Drv.UC2GL4RenderDevice.
#
# The renderer is Source/UC2GLDrv, compiled once; this package is a subclass of its device whose entry points are
# the context's own or, for what those contexts no longer have, Src/UC2GL4Compat.cpp's. No GL library is linked.
#=============================================================================

if(NOT TARGET UC2GLDrv)
  return()
endif()

project(UC2GL4Drv CXX)

add_library(${PROJECT_NAME} ${LIB_TYPE} Src/UC2GL4Drv.cpp Src/UC2GL4Compat.cpp Src/GL4Transcode.cpp)

target_include_directories(${PROJECT_NAME} PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/Inc PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/Src)

target_compile_definitions(${PROJECT_NAME} PRIVATE GPackage=GUC2GL4DrvPackage ThisPackage=UC2GL4Drv)

target_link_libraries(${PROJECT_NAME} PUBLIC UC2GLDrv Engine PRIVATE SDL2::SDL2-static)

# The ASTC and ETC2 encoders of a GPU without S3TC: gl4es's build makes the library, nothing else of gl4es is used.
if(TARGET texencoders)
  target_link_libraries(${PROJECT_NAME} PRIVATE texencoders)
  target_compile_definitions(${PROJECT_NAME} PRIVATE GL4_TEXENCODERS)
endif()
