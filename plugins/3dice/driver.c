// SPDX-License-Identifier: Apache-2.0
// Separate process linked with EPFL 3D-ICE 4.0. The working directory is
// private to this run. Each short-lived GVSoC hook opens one local connection.
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#include "stack_file_parser.h"
#include "thermal_data.h"

struct region {
    const char *die;
    FloorplanElement_t *element;
    Temperature_t *layer;
};

// Use 3D-ICE's parsed names and queues. JSON key order and the order of dies
// in the stack file need not agree with the solver's internal numbering.
static int regions(struct region *map, StackDescription_t *stack, ThermalData_t *data)
{
    Dimensions_t *dims = stack->Dimensions;
    unsigned i = 0;
    for (StackElementListNode_t *s = stack_element_list_begin(&stack->StackElements);
         s; s = stack_element_list_next(s)) {
        StackElement_t *die = stack_element_list_data(s);
        if (die->SEType != TDICE_STACK_ELEMENT_DIE)
            continue;
        Floorplan_t *plan = &die->Pointer.Die->Floorplan;
        // Non-uniform meshes use global cell indices. Uniform meshes use
        // offsets relative to the die's source layer.
        CellIndex_t base = dims->NonUniform ? 0 : get_cell_offset_in_stack(
            dims, get_source_layer_offset(die), first_row(dims), first_column(dims));
        for (FloorplanElementListNode_t *f = floorplan_element_list_begin(&plan->ElementsList);
             f; f = floorplan_element_list_next(f)) {
            FloorplanElement_t *element = floorplan_element_list_data(f);
            if (!is_empty_powers_queue(element->PowerValues)) {
                fprintf(stderr, "Remove embedded power values from %s.%s\n", die->Id, element->Id);
                return -1;
            }
            map[i++] = (struct region){die->Id, element, data->Temperatures + base};
        }
    }
    return 0;
}

static int serve(int listener, struct region *map, unsigned count,
                 ThermalData_t *data, Dimensions_t *dims, Analysis_t *analysis)
{
    for (;;) {
        int client = accept(listener, NULL, NULL);
        if (client < 0)
            return -1;
        FILE *input = fdopen(client, "r");
        FILE *output = fdopen(dup(client), "w");
        if (!input || !output)
            return -1;
        int phase = fgetc(input);
        if (phase == 'Q') {
            fclose(input);
            fclose(output);
            return 0;
        }
        if (phase != 'U' && phase != 'F')
            return -1;
        for (unsigned i = 0; i < count; ++i) {
            double watts;
            if (fscanf(input, "%lf", &watts) != 1 || !isfinite(watts) || watts < 0)
                return -1;
            put_into_powers_queue(map[i].element->PowerValues, watts);
        }
        fclose(input);
        if (emulate_slot(data, dims, analysis) != TDICE_SLOT_DONE)
            return -1;
        for (unsigned i = 0; i < count; ++i) {
            double kelvin = get_avg_temperature_floorplan_element(
                map[i].element, dims, map[i].layer);
            fprintf(output, "%.17g\n", kelvin);
        }
        if (fclose(output) != 0)
            return -1;
        if (phase == 'F')
            return 0;
    }
}

int main(int argc, char **argv)
{
    if (argc != 2)
        return EXIT_FAILURE;
    StackDescription_t stack;
    Analysis_t analysis;
    Output_t output;
    ThermalData_t data;
    stack_description_init(&stack);
    analysis_init(&analysis);
    output_init(&output);
    thermal_data_init(&data);
    if (parse_stack_description_file(argv[1], &stack, &analysis, &output) != TDICE_SUCCESS)
        return EXIT_FAILURE;
    if (analysis.AnalysisType != TDICE_ANALYSIS_TYPE_TRANSIENT || !analysis.SlotLength ||
        fabs(analysis.StepTime * analysis.SlotLength - analysis.SlotTime) >
            1e-10 * analysis.SlotTime) {
        fprintf(stderr, "Expected a transient stack with an integer number of steps per slot\n");
        return EXIT_FAILURE;
    }
    if (thermal_data_build(&data, &stack.StackElements, stack.Dimensions,
                           &analysis, &stack.Materials) != TDICE_SUCCESS)
        return EXIT_FAILURE;
    unsigned count = get_total_number_of_floorplan_elements(&stack);
    struct region *map = calloc(count, sizeof(*map));
    if (!count || !map || regions(map, &stack, &data))
        return EXIT_FAILURE;

    struct sockaddr_un address = {.sun_family = AF_UNIX, .sun_path = "ice.sock"};
    int listener = socket(AF_UNIX, SOCK_STREAM, 0);
    if (listener < 0 || bind(listener, (struct sockaddr *)&address, sizeof(address)) ||
        listen(listener, 1)) {
        perror("3D-ICE local socket");
        return EXIT_FAILURE;
    }
    FILE *info = fopen("regions.tmp", "w");
    if (!info)
        return EXIT_FAILURE;
    fprintf(info, "%.17g %.17g\n", analysis.SlotTime, analysis.InitialTemperature);
    for (unsigned i = 0; i < count; ++i)
        fprintf(info, "%s.%s\n", map[i].die, map[i].element->Id);
    if (fclose(info) || rename("regions.tmp", "regions.txt"))
        return EXIT_FAILURE;
    int status = serve(listener, map, count, &data, stack.Dimensions, &analysis);
    close(listener);
    unlink(address.sun_path);
    free(map);
    thermal_data_destroy(&data);
    stack_description_destroy(&stack);
    output_destroy(&output);
    return status == 0 ? EXIT_SUCCESS : EXIT_FAILURE;
}
