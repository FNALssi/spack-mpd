# CMake's generated Darwin install_name_tool calls do not check their exit status.
# Install-time only: stop before MPD registers a package with broken load commands.
if(CMAKE_HOST_APPLE)
  install(CODE [==[
function(execute_process)
  cmake_parse_arguments(PARSE_ARGV 0 _mpd_install
    "OUTPUT_QUIET;ERROR_QUIET;OUTPUT_STRIP_TRAILING_WHITESPACE;ERROR_STRIP_TRAILING_WHITESPACE;ECHO_OUTPUT_VARIABLE;ECHO_ERROR_VARIABLE"
    "RESULT_VARIABLE;RESULTS_VARIABLE;OUTPUT_VARIABLE;ERROR_VARIABLE;COMMAND_ERROR_IS_FATAL;WORKING_DIRECTORY;TIMEOUT;INPUT_FILE;OUTPUT_FILE;ERROR_FILE;ENCODING;COMMAND_ECHO"
    "COMMAND")
  set(_mpd_install_call "_execute_process(")
  math(EXPR _mpd_install_last "${ARGC} - 1")
  if(ARGC GREATER 0)
    foreach(_mpd_install_index RANGE 0 ${_mpd_install_last})
      # ARGV expansion as a list would lose empty arguments and split semicolons.
      set(_mpd_install_argument "${ARGV${_mpd_install_index}}")
      set(_mpd_install_equals "=")
      string(FIND "${_mpd_install_argument}]" "]${_mpd_install_equals}]" _mpd_install_close)
      while(NOT _mpd_install_close EQUAL -1)
        string(APPEND _mpd_install_equals "=")
        string(FIND "${_mpd_install_argument}]" "]${_mpd_install_equals}]" _mpd_install_close)
      endwhile()
      string(APPEND _mpd_install_call
        " [${_mpd_install_equals}[
${_mpd_install_argument}]${_mpd_install_equals}]")
    endforeach()
  endif()
  if(NOT DEFINED _mpd_install_RESULT_VARIABLE
     AND NOT DEFINED _mpd_install_RESULTS_VARIABLE
     AND NOT DEFINED _mpd_install_COMMAND_ERROR_IS_FATAL)
    string(APPEND _mpd_install_call " COMMAND_ERROR_IS_FATAL ANY")
  endif()
  string(APPEND _mpd_install_call ")")
  cmake_language(EVAL CODE "${_mpd_install_call}")
  # A function scope must not swallow the native command's output variables.
  foreach(_mpd_install_keyword RESULT_VARIABLE RESULTS_VARIABLE OUTPUT_VARIABLE ERROR_VARIABLE)
    if(DEFINED _mpd_install_${_mpd_install_keyword})
      set(_mpd_install_variable "${_mpd_install_${_mpd_install_keyword}}")
      if(DEFINED ${_mpd_install_variable})
        set("${_mpd_install_variable}" "${${_mpd_install_variable}}" PARENT_SCOPE)
      else()
        unset("${_mpd_install_variable}" PARENT_SCOPE)
      endif()
    endif()
  endforeach()
endfunction()
]==] ALL_COMPONENTS)
endif()

# A macro keeps the snapshots in the including directory's scope.
macro(mpd_snapshot_cache)
  foreach(_mpd_cache_variable ${ARGV})
    if(DEFINED CACHE{${_mpd_cache_variable}})
      set(_MPD_CACHE_${_mpd_cache_variable} "$CACHE{${_mpd_cache_variable}}")
    else()
      unset(_MPD_CACHE_${_mpd_cache_variable})
    endif()
  endforeach()
  unset(_mpd_cache_variable)
endmacro()

function(_mpd_finalize_targets directory)
  get_property(targets DIRECTORY "${directory}" PROPERTY BUILDSYSTEM_TARGETS)
  foreach(target IN LISTS targets)
    get_target_property(type "${target}" TYPE)
    if(NOT type MATCHES "^(EXECUTABLE|SHARED_LIBRARY|MODULE_LIBRARY)$")
      continue()
    endif()
    # Subprojects may override the variable before creating their targets.
    set_property(TARGET "${target}" PROPERTY INSTALL_RPATH_USE_LINK_PATH OFF)
    if(APPLE)
      # max_install_names only reserves growth of existing load commands, not
      # space for new LC_RPATH commands. Reserve their full aligned footprint.
      get_target_property(rpaths "${target}" INSTALL_RPATH)
      set(headerpad 1024)
      if(rpaths)
        foreach(rpath IN LISTS rpaths)
          string(LENGTH "${rpath}" length)
          math(EXPR headerpad "${headerpad} + ((${length} + 12 + 1 + 7) / 8) * 8")
        endforeach()
      endif()
      math(EXPR headerpad "${headerpad}" OUTPUT_FORMAT HEXADECIMAL)
      target_link_options("${target}" PRIVATE "LINKER:-headerpad,${headerpad}")
    endif()
  endforeach()
  get_property(children DIRECTORY "${directory}" PROPERTY SUBDIRECTORIES)
  foreach(child IN LISTS children)
    _mpd_finalize_targets("${child}")
  endforeach()
endfunction()

function(develop pkg)
  # CMP0077: option() honors existing normal variables.
  cmake_policy(SET CMP0077 NEW)
  # CMP0126: set(... CACHE ...) preserves existing normal-variable bindings.
  cmake_policy(SET CMP0126 NEW)
  # Keep these behaviors when a subproject declares an older CMake minimum version.
  set(CMAKE_POLICY_DEFAULT_CMP0077 NEW)
  set(CMAKE_POLICY_DEFAULT_CMP0126 NEW)
  install(CODE "execute_process(COMMAND spack python ensure-install-directory.py\
                                        ${MPD_PROJECT_NAME} ${${pkg}_HASH}\
                                WORKING_DIRECTORY ${CWD} COMMAND_ERROR_IS_FATAL ANY)")
  install(CODE "set(CMAKE_INSTALL_PREFIX ${${pkg}_INSTALL_PREFIX})")
  string(REPLACE "-" "_" pkg_with_underscores ${pkg})
  string(TOLOWER "${pkg_with_underscores}" pkg_with_underscores)
  if (COMMAND set_${pkg_with_underscores}_variables)
    cmake_language(CALL "set_${pkg_with_underscores}_variables")
  endif()
  # Inspect installations at configure time, after dependencies have been installed.
  set(CMAKE_INSTALL_RPATH "")
  set(CMAKE_INSTALL_RPATH_USE_LINK_PATH OFF)
  foreach(prefix IN LISTS ${pkg}_INSTALL_RPATH_PREFIXES)
    if(prefix IN_LIST _MPD_DEVELOPED_PREFIXES)
      # Only installed artifacts use these destinations. Do not inspect older
      # installations of developed packages: their libraries may have a stale ABI.
      list(APPEND CMAKE_INSTALL_RPATH "${prefix}/lib" "${prefix}/lib64")
      continue()
    endif()
    set(library_dirs "")
    set(pending_dirs "${prefix}")
    while(pending_dirs)
      list(POP_FRONT pending_dirs directory)
      if(NOT IS_DIRECTORY "${directory}")
        continue()
      endif()
      file(GLOB library_files LIST_DIRECTORIES false
           "${directory}/*.so" "${directory}/*.so.*"
           "${directory}/*.dylib" "${directory}/*.bundle")
      foreach(library IN LISTS library_files)
        get_filename_component(library_name "${library}" NAME)
        if(EXISTS "${library}" AND NOT IS_DIRECTORY "${library}"
           AND library_name MATCHES "[.](so([.][0-9]+)*|dylib|bundle)$")
          # Keep prefix-relative paths, including valid library-file symlinks.
          list(APPEND library_dirs "${directory}")
          break()
        endif()
      endforeach()
      # Inspect visible directory aliases directly, but never descend through them.
      # The selected prefix itself may be an alias; retain that spelling throughout.
      if(IS_SYMLINK "${directory}" AND NOT directory STREQUAL prefix)
        continue()
      endif()
      # Enumerate one directory at a time rather than globbing every installed file.
      file(GLOB children LIST_DIRECTORIES true "${directory}/*")
      foreach(child IN LISTS children)
        if(IS_DIRECTORY "${child}")
          list(APPEND pending_dirs "${child}")
        endif()
      endforeach()
    endwhile()
    list(SORT library_dirs)
    list(APPEND CMAKE_INSTALL_RPATH ${library_dirs})
  endforeach()
  list(REMOVE_DUPLICATES CMAKE_INSTALL_RPATH)
  # Keep the preset's dependency-view BUILD_RPATH separate from INSTALL_RPATH.
  # CMake adds linked build-tree library directories automatically; installed
  # developed-package paths could instead load incompatible older libraries.
  add_subdirectory("${MPD_SOURCE_DIR}/${pkg}" "${CMAKE_BINARY_DIR}/${pkg}")
  _mpd_finalize_targets("${MPD_SOURCE_DIR}/${pkg}")
  install(CODE "execute_process(COMMAND spack python add-to-database.py\
                                        ${MPD_PROJECT_NAME} ${${pkg}_HASH}\
                                WORKING_DIRECTORY ${CWD} COMMAND_ERROR_IS_FATAL ANY)")
endfunction()
