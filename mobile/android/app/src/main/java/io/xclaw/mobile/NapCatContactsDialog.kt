package io.xclaw.mobile

import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.ArrayAdapter
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.TextView
import androidx.appcompat.app.AlertDialog
import androidx.core.widget.doAfterTextChanged
import com.google.android.material.button.MaterialButton
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.textfield.TextInputEditText
import com.google.android.material.textfield.TextInputLayout
import io.xclaw.mobile.databinding.ActivityNapcatBinding

internal class NapCatContactsDialog(
    private val activity: NapCatActivity,
    private val binding: ActivityNapcatBinding,
    private val auth: NapCatAuthenticationController,
) {
    private var managementDialog: AlertDialog? = null
    private var friends: List<NapCatContactItem>? = null
    private var groups: List<NapCatContactItem>? = null
    private var friendsUnavailable = false
    private var groupsUnavailable = false

    init {
        binding.friendsButton.setOnClickListener { friends?.let { showContacts("好友", "QQ 号", it, "private") } }
        binding.groupsButton.setOnClickListener { groups?.let { showContacts("群聊", "群号", it, "group") } }
    }

    fun dismiss() { managementDialog?.dismiss() }

    fun trimMemory() {
        if (managementDialog?.isShowing != true) {
            clearContacts()
        }
    }

    suspend fun load() {
        friends = auth.request({ friendsUnavailable = true }) { auth.authorized(auth.api::getFriendList) }
        render()
        if (auth.credential == null) return
        groups = auth.request({ groupsUnavailable = true }) { auth.authorized(auth.api::getGroupList) }
        render()
    }

    fun render() {
        renderContactCount(binding.friendsButton, "好友", friends, friendsUnavailable)
        renderContactCount(binding.groupsButton, "群聊", groups, groupsUnavailable)
    }

    private fun renderContactCount(
        button: MaterialButton,
        label: String,
        contacts: List<NapCatContactItem>?,
        unavailable: Boolean,
    ) {
        val count = contacts?.size?.toString() ?: if (unavailable) "暂不可用" else "加载中…"
        button.text = "$label\n$count"
        button.isEnabled = contacts != null
    }

    private fun showContacts(title: String, idLabel: String, contacts: List<NapCatContactItem>, scope: String) {
        val content = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(activity.dp(20), activity.dp(8), activity.dp(20), 0)
        }
        val search = TextInputEditText(activity).apply {
            isSingleLine = true
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO
        }
        content.addView(TextInputLayout(activity).apply {
            hint = "搜索名称或$idLabel"
            endIconMode = TextInputLayout.END_ICON_CLEAR_TEXT
            addView(search, LinearLayout.LayoutParams(-1, -2))
        }, LinearLayout.LayoutParams(-1, -2))
        val adapter = object : ArrayAdapter<NapCatContactItem>(activity, android.R.layout.simple_list_item_2, mutableListOf()) {
            override fun getView(position: Int, convertView: View?, parent: ViewGroup): View {
                val row = convertView ?: activity.layoutInflater.inflate(android.R.layout.simple_list_item_2, parent, false)
                val item = requireNotNull(getItem(position))
                row.findViewById<TextView>(android.R.id.text1).text = item.name
                row.findViewById<TextView>(android.R.id.text2).text =
                    listOf(item.id, item.subtitle).filter(String::isNotBlank).joinToString(" · ")
                return row
            }
        }
        val results = FrameLayout(activity)
        val list = ListView(activity).apply { this.adapter = adapter }
        val empty = activity.detailText("").apply { gravity = Gravity.CENTER }
        results.addView(list, ViewGroup.LayoutParams(-1, -1))
        results.addView(empty, ViewGroup.LayoutParams(-1, -1))
        content.addView(results, LinearLayout.LayoutParams(-1, (activity.resources.displayMetrics.heightPixels * 0.37f).toInt().coerceAtMost(activity.dp(320))))
        list.emptyView = empty
        fun filter(query: String) {
            adapter.setNotifyOnChange(false)
            adapter.clear()
            adapter.addAll(filterNapCatContacts(contacts, query))
            empty.text = if (contacts.isEmpty()) "暂无$title" else "没有匹配的$title"
            adapter.notifyDataSetChanged()
            list.setSelection(0)
        }
        search.doAfterTextChanged { filter(it?.toString().orEmpty()) }
        filter("")
        content.isFocusableInTouchMode = true
        content.requestFocus()
        val popup = MaterialAlertDialogBuilder(activity)
            .setTitle(title)
            .setView(content)
            .setNegativeButton("关闭", null)
            .create()
        list.setOnItemClickListener { _, _, position, _ ->
            val item = adapter.getItem(position) ?: return@setOnItemClickListener
            showManagementDialog(MaterialAlertDialogBuilder(activity)
                .setTitle(item.name)
                .setItems(arrayOf("复制$idLabel", "去看板配置权限")) { _, choice ->
                    when (choice) {
                        0 -> {
                            activity.copyNapCatText(idLabel, item.id)
                            activity.toast("已复制$idLabel")
                        }
                        1 -> {
                            val target = runCatching {
                                if (scope == "group") {
                                    PermissionJumpTarget(scope = scope, groupId = item.id, label = item.name)
                                } else {
                                    PermissionJumpTarget(scope = scope, userId = item.id, label = item.name)
                                }
                            }.getOrNull()
                            if (target == null) {
                                activity.toast("${idLabel}格式无效，无法配置权限")
                                showManagementDialog(popup)
                            } else {
                                activity.setResult(android.app.Activity.RESULT_OK, target.toIntent())
                                activity.finish()
                            }
                        }
                    }
                }
                .setNegativeButton("取消") { _, _ -> showManagementDialog(popup) }
                .setOnCancelListener { showManagementDialog(popup) }
                .create())
        }
        showManagementDialog(popup)
        popup.window?.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
    }

    fun showManagementDialog(dialog: AlertDialog) {
        managementDialog?.dismiss()
        managementDialog = dialog
        dialog.setOnDismissListener { if (managementDialog === dialog) managementDialog = null }
        dialog.showSecure()
    }

    fun clearContacts() {
        friends = null
        groups = null
        friendsUnavailable = false
        groupsUnavailable = false
        render()
    }

}

internal fun filterNapCatContacts(contacts: List<NapCatContactItem>, query: String): List<NapCatContactItem> {
    val keyword = query.trim()
    return contacts.filter {
        it.name.contains(keyword, ignoreCase = true) || it.id.contains(keyword) ||
            it.subtitle.contains(keyword, ignoreCase = true)
    }
}
