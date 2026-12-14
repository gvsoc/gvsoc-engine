# SPDX-License-Identifier: Apache-2.0
# Only invoked explicitly, with the root of a built 3D-ICE 4.0 tree.
ifndef ICE_ROOT
$(error Set ICE_ROOT to your 3D-ICE 4.0 build directory)
endif
3DICE_MAIN := $(abspath $(ICE_ROOT))
include $(3DICE_MAIN)/makefile.def

gvsoc-3dice-driver: driver.c $(3DICE_LIB_A)
	$(CC) $(CPPFLAGS) $(CFLAGS) -Wall -Wextra -I$(3DICE_INCLUDE) -I$(SLU_INCLUDE) \
	    -o $@ $< $(LDFLAGS) $(3DICE_LIB_A) $(SLU_LIBS) -lm -ldl
