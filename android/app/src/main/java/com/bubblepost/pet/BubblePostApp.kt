package com.bubblepost.pet

import android.app.Application

class BubblePostApp : Application() {
    /** 未勾选“记住连接”时，token 只保留在这个进程内。 */
    var sessionConnection: ConnectionConfig? = null
    var sessionRemembered: Boolean = false
}
