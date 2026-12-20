# chipcompiler.project.records.mpc

Owns selection and validation of MPC records for project initialization, project
manifests, and workspace specs. Keep this package safe to import on CLI startup.
Do not import `chipcompiler.data` or load CLI modules at runtime.
