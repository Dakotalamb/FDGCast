// Test-only observer module. Exercises the real production FDGCast Control dock.
#include <obs-module.h>
#include <obs-frontend-api.h>
#include <QApplication>
#include <QDialog>
#include <QDockWidget>
#include <QEventLoop>
#include <QFile>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QMainWindow>
#include <QPushButton>
#include <QScreen>
#include <QScrollArea>
#include <QScrollBar>
#include <QTimer>
#include <stdexcept>
OBS_DECLARE_MODULE()
MODULE_EXPORT const char *obs_module_description(void){return "FDGCast Control size QA (test only)";}
static void require(bool ok,const char *message){if(!ok)throw std::runtime_error(message);}
static void settle(){QEventLoop loop;QTimer::singleShot(120,&loop,&QEventLoop::quit);loop.exec();}
static void verify()
{
    QJsonObject report;
    const auto path=qEnvironmentVariable("FDGCAST_CONTROL_QA_REPORT");
    try {
        auto *main=static_cast<QMainWindow *>(obs_frontend_get_main_window());
        auto *control=main->findChild<QWidget *>("forgecastDock");require(control,"Production FDGCast Control not loaded");
        QDockWidget *dock=nullptr;
        for(auto *parent=control->parentWidget();parent;parent=parent->parentWidget())
            if((dock=qobject_cast<QDockWidget *>(parent)))break;
        require(dock,"FDGCast Control dock host missing");
        auto *scroll=control->findChild<QScrollArea *>("forgecastControlScroll");require(scroll,"Control scrolling missing");
        dock->setFloating(true);dock->show();dock->resize(360,180);dock->move(30,30);dock->raise();settle();
        report["small_height"]=dock->height();
        require(dock->height()<=190,"Control dock could not shrink to requested height");
        require(scroll->verticalScrollBar()->maximum()>0,"Controls overflow without scrolling");
        QJsonArray accessible;
        for(auto *button:control->findChildren<QPushButton *>()) {
            if(!button->isVisible())continue;
            scroll->ensureWidgetVisible(button,0,0);settle();
            auto center=scroll->viewport()->mapFromGlobal(button->mapToGlobal(button->rect().center()));
            require(scroll->viewport()->rect().contains(center),"Visible control cannot be reached by scrolling");
            accessible.append(button->text());
        }
        report["accessible_controls"]=accessible;
        require(accessible.size()>=5,"Expected controls missing from production dock");
        dock->screen()->grabWindow(0).save(path+"-short.png");
        dock->resize(360,680);settle();
        require(dock->height()>=600,"Control dock cannot grow again");
        dock->resize(360,110);settle();
        require(dock->height()<=120,"Control dock cannot shrink a second time");
        scroll->verticalScrollBar()->setValue(0);settle();
        dock->screen()->grabWindow(0).save(path+"-shorter.png");
        report["success"]=true;
    }catch(const std::exception &e){report["success"]=false;report["error"]=QString::fromUtf8(e.what());}
    QFile out(path);if(out.open(QIODevice::WriteOnly))out.write(QJsonDocument(report).toJson());
    QTimer::singleShot(300,qApp,[]{
        for(auto *w:qApp->topLevelWidgets())if(auto *dialog=qobject_cast<QDialog *>(w))dialog->reject();
        static_cast<QWidget *>(obs_frontend_get_main_window())->close();
    });
}
static void event(enum obs_frontend_event value,void *){if(value==OBS_FRONTEND_EVENT_FINISHED_LOADING)QTimer::singleShot(2000,qApp,verify);}
bool obs_module_load(void){return true;}
void obs_module_post_load(void){obs_frontend_add_event_callback(event,nullptr);}
void obs_module_unload(void){obs_frontend_remove_event_callback(event,nullptr);}
