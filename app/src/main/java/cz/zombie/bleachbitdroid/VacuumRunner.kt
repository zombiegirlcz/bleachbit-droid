package cz.zombie.bleachbitdroid

import android.content.Context
import org.json.JSONObject

/**
 * Runs one SQL statement for the Python core, as this app's own uid.
 *
 * Only the statement travels: which databases may be rebuilt, what is checked
 * first and how much it freed is decided in `_SqliteMixin`, where it can be
 * tested without Android. The answer has the same JSON shape the shell runners
 * use (`{code, stdout, stderr}`).
 *
 * This covers our own and shared databases. Other apps' databases have to be
 * opened as the app that owns them, so on the root tier `RootBackend` starts
 * the same `sqlite3` itself through `su <uid>`.
 */
class VacuumRunner(private val context: Context) {

    @Suppress("unused") // called from Python via Chaquopy, by this name
    fun run(path: String, statement: String): String {
        val r = GuestTool.sqlite(context, path, statement)
        return JSONObject().apply {
            put("code", r.exitCode)
            put("stdout", r.stdout)
            put("stderr", if (r.timedOut) "sqlite3 timed out" else r.stderr)
        }.toString()
    }
}
