"""A fixed, made-up diff for trying the pipeline without GitHub.

handler.py uses it only in dry-run mode with no GITHUB_TOKEN.
"""

SAMPLE_DIFF = """\
diff --git a/reviewloop_sample/greeting.py b/reviewloop_sample/greeting.py
new file mode 100644
--- /dev/null
+++ b/reviewloop_sample/greeting.py
@@ -0,0 +1,3 @@
+# Built-in ReviewLoop sample. It is not part of any pull request.
+def greet(name):
+    return "Hello, " + name
"""
