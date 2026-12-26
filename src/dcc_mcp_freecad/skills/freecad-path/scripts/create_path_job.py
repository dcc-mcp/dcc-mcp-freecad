from dcc_mcp_core.skill import run_main

from dcc_mcp_freecad.skill_tools import bridge_main

main = bridge_main("create_path_job", "FreeCAD Path job created and verified.")

if __name__ == "__main__":
    run_main(main)
