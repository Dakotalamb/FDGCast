// FDGCast: host OBS's existing editor without duplicating rendering or controls.
#pragma once
#include <QMainWindow>
#include <QPointer>
#include <QVBoxLayout>

class ClassicPreviewHost : public QWidget {
    QPointer<QMainWindow> main;
    QPointer<QWidget> editor;
public:
    explicit ClassicPreviewHost(QMainWindow *window) : main(window)
    {
        auto *layout = new QVBoxLayout(this);
        layout->setContentsMargins(0, 0, 0, 0);
        setMinimumSize(100, 60);
    }
    bool attach()
    {
        if (editor) return true;
        if (!main || !main->centralWidget()) return false;
        auto *candidate = main->centralWidget();
        // These are private OBS UI names. Fail closed on an unknown frontend
        // instead of moving an unrelated central widget or building a dummy view.
        if (!candidate->findChild<QWidget *>("preview") ||
            !candidate->findChild<QWidget *>("previewContainer")) return false;
        editor = main->takeCentralWidget();
        layout()->addWidget(editor);
        editor->show();
        return true;
    }
    void restore()
    {
        if (!editor || !main) return;
        // Do not overwrite a new central widget installed by another plugin.
        if (main->centralWidget()) return;
        layout()->removeWidget(editor);
        main->setCentralWidget(editor);
        editor->show();
        editor.clear();
    }
    bool attached() const { return !editor.isNull(); }
    ~ClassicPreviewHost() override { restore(); }
};
